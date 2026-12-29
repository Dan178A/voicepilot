# VoicePilot — MVP Design Spec

**Fecha:** 2026-12-28 · **Autor:** Daniel Silva · **Estado:** aprobado para implementación (plan en `docs/superpowers/plans/2026-12-28-voicepilot-mvp.md`)

## 1. Objetivo

Servicio en producción (desplegable) que demuestra un **agente de voz de IA para admisión de una agencia de home care**, sobre **Twilio ConversationRelay**:

- atiende llamadas entrantes y salientes;
- califica leads y agenda/realiza seguimientos respetando la ventana TCPA (8:00–21:00 hora local del destinatario) y la lista de opt-out;
- guía al llamante por un formulario de admisión (JSON o PDF) en lenguaje sencillo, campo por campo;
- avisa al equipo por webhook cuando alguien necesita ayuda y transfiere la llamada a una persona cuando corresponde;
- al terminar la llamada produce **resumen + resultado estructurado** (`CallOutcome`), guarda transcripción y lo **entrega al sistema del cliente por webhook firmado, con reintentos e idempotencia**.

**No-goals del MVP:** facturación, panel multiusuario con login, grabación/almacenamiento de audio, integración con un CRM concreto, cumplimiento HIPAA formal (solo diseño HIPAA-aware).

## 2. Por qué Twilio ConversationRelay (recomendación técnica)

- Twilio expone el WebSocket **ConversationRelay**: Twilio hace ASR y TTS (voces de ElevenLabs incluidas) y envía al servidor **texto** (`prompt`, `interrupt`, `dtmf`, `end`); el servidor responde con `{"type":"text","token":…,"last":true}`. Menos superficie de fallo que puentear audio crudo (Media Streams), y la lógica de negocio queda en Python (testeable sin telefonía).
- Alternativas documentadas en README: **ElevenLabs Agents** (plataforma gestionada, más rápida de lanzar, menos control del orquestador) y **OpenAI Realtime** (audio bidireccional, más trabajo de audio). La capa `LLMClient` es un adaptador compatible con OpenAI (`base_url` + `model` configurables).
- El número humano de transferencia y el remitente salen de configuración; las llamadas salientes usan la API REST de Twilio a través de un cliente inyectable (`TwilioClient`, con `FakeTwilioClient` para tests).

## 3. Arquitectura

```
Llamante ── PSTN ── Twilio Voice
                     │  POST /webhooks/twilio/voice        → TwiML <Connect><ConversationRelay url=wss://…/ws/relay/{call_id}>
                     │  WSS  /ws/relay/{call_id}           ← setup · prompt · interrupt · dtmf · end
                     │                                        → {"type":"text","token":…,"last":true}
                     │  POST /webhooks/twilio/connect/{id} → <Dial> humano | <Hangup/>
                     │  POST /webhooks/twilio/status       → actualiza estado; al completar → finalize
                     ▼
              FastAPI (voicepilot/)
                 ├── relay.py     → AgentSession (agent.py) ── LLMClient (llm.py: OpenAI-compatible | FakeLLM)
                 │                        └── tools.py: qualify_lead · record_form_answer · schedule_followup
                 │                                     alert_team · transfer_to_human · lookup_caller
                 ├── followups.py → ventana TCPA 8–21, DNC, TwilioClient.start_call (llamada saliente)
                 ├── postcall.py  → CallOutcome (LLM → JSON, con fallback determinista)
                 ├── webhooks.py  → POST firmado al sistema del cliente (reintentos + idempotencia)
                 └── SQLAlchemy async (SQLite en dev/tests · PostgreSQL 17 en docker-compose/CI/prod)
```

## 4. Modelo de datos (SQLAlchemy 2 async)

| Tabla | Columnas |
|---|---|
| `calls` | `id` (uuid str, pk) · `twilio_call_sid` (unique, nullable) · `direction` (`inbound`/`outbound`) · `from_number` · `to_number` · `status` (`queued`/`in_progress`/`completed`/`failed`/`transferred`) · `started_at` · `ended_at` · `summary` · `outcome_json` (JSON) · `transfer_requested` (bool) · `handoff_reason` · `created_at` |
| `turns` | `id` (pk) · `call_id` (fk) · `role` (`caller`/`assistant`/`system`/`tool`) · `text` · `interrupted` (bool) · `created_at` |
| `leads` | `id` (pk) · `call_id` (fk, unique) · `full_name` · `phone` · `relationship` · `care_needs` · `state` · `zip_code` (columna `zip_code`, clave del tool `"zip"`) · `urgency` (`high`/`medium`/`low`/`none`) · `consent` (bool) · `qualified` (bool) · `score` (int) · `created_at` · `updated_at` |
| `form_answers` | `id` (pk) · `call_id` · `form_id` · `field_key` · `answer` · `created_at` · unique `(call_id, form_id, field_key)` |
| `followups` | `id` (pk) · `call_id` · `phone` · `reason` · `timezone` · `due_at` (UTC) · `status` (`scheduled`/`placed`/`cancelled`/`skipped`) · `attempts` · `placed_at` · `created_at` |
| `alerts` | `id` (pk) · `call_id` · `kind` · `message` · `status` (`pending`/`sent`/`failed`) · `created_at` · `sent_at` |
| `opt_outs` | `id` (pk) · `phone` (unique) · `reason` · `created_at` |
| `webhook_deliveries` | `id` (pk) · `call_id` · `event` · `url` · `payload_json` (JSON) · `idempotency_key` (unique) · `status` (`pending`/`sent`/`failed`) · `attempts` · `last_status_code` · `last_error` · `created_at` · `delivered_at` |

Fechas: UTC, `DateTime(timezone=True)`; al leer desde SQLite se normalizan a UTC si vienen *naive*.

## 5. Contratos HTTP / WS

| Método y ruta | Auth | Comportamiento |
|---|---|---|
| `GET /health` | pública | `{"status":"ok","service":"voicepilot","components":{"database":"ok","llm":"fake"|"configured","twilio_signature_validation":true|false}}` |
| `POST /webhooks/twilio/voice[?followup_id=…]` | firma Twilio | Form-encoded (`CallSid`, `From`, `To`). Valida `X-Twilio-Signature` contra `{public_base_url}{path}[?query]`; si inválida o sin `twilio_auth_token` → **403**. Crea (o reutiliza por `CallSid`) la llamada y responde `application/xml`: `<Response><Connect action="{base}/webhooks/twilio/connect/{call_id}"><ConversationRelay url="{wss}/ws/relay/{call_id}" voice="{relay_voice}" language="{relay_language}" /></Connect></Response>` |
| `POST /webhooks/twilio/connect/{call_id}` | firma Twilio | Tras cerrarse el relay. Si `transfer_requested` → `<Response><Dial>{human_transfer_number}</Dial></Response>` y estado `transferred`; si no → `<Response><Hangup/></Response>` y estado `completed` (idempotente). |
| `POST /webhooks/twilio/status` | firma Twilio | `CallSid`, `CallStatus`. Actualiza por `twilio_call_sid` (idempotente). Si estado final (`completed`/`failed`) y la llamada no tiene `outcome_json` → ejecuta `finalize_call`. |
| `WS /ws/relay/{call_id}` | — | Protocolo ConversationRelay (ver §6). |
| `GET /api/calls?limit=50` | `X-API-Key` | Lista: `[{id,direction,from_number,to_number,status,started_at,ended_at,outcome,summary}]`. Teléfonos enmascarados (`+1******1234` → se muestran solo los últimos 4: `***1234`). |
| `GET /api/calls/{call_id}` | `X-API-Key` | `{call, transcript:[{role,text,interrupted,created_at}], lead, form_answers:{field:answer}, followups:[…], alerts:[…]}` (404 si no existe). |
| `GET /api/leads` | `X-API-Key` | Lista de leads. |
| `GET /api/alerts` | `X-API-Key` | Lista de alertas. |
| `GET /` | pública | Dashboard HTML mínimo (tabla de llamadas con teléfonos enmascarados, estado, outcome). |

API key: header `X-API-Key`; comparación con `hmac.compare_digest`; 401 si falta o no coincide (`{"detail":"invalid api key"}`).

## 6. Protocolo del WebSocket `/ws/relay/{call_id}`

Mensajes entrantes de Twilio (JSON): `{"type":"setup", …}`, `{"type":"prompt","voicePrompt":str,"last":bool}`, `{"type":"interrupt", …}`, `{"type":"dtmf","digit":str}`, `{"type":"end", …}`.

- `setup` → el servidor envía el saludo (texto plano en un solo mensaje): `GREETING` = `"Thanks for calling BrightPath Home Care. This call is handled by an AI assistant and may be recorded for quality. How can I help you today?"` → `{"type":"text","token":GREETING,"last":true}`.
- `prompt` → registra el turno `caller`; lanza `AgentSession.respond(text)` en una tarea; al terminar registra turno `assistant` y envía `{"type":"text","token":reply,"last":true}`.
- `interrupt` → si hay una respuesta en curso: la cancela (`task.cancel()`), **no se envía texto obsoleto**, y registra turno `system` con texto `"caller interrupted"`. Si no hay nada en curso, solo registra el turno.
- `dtmf` → registra turno `system` `"dtmf: {digit}"` (sin respuesta).
- `end` (o desconexión) → cancela tarea en curso, fija `ended_at`/`status="completed"` (si no estaba transferida) y ejecuta `finalize_call` una sola vez (idempotente).
- Errores: si `AgentSession.respond` lanza excepción, se registra y se envía texto de reserva `"Sorry, I had trouble with that. Could you say it again?"`; el WS no se cae.
- Mensajes desconocidos: se ignoran.

## 7. Agente (`agent.py`) y herramientas (`tools.py`)

**Persona:** "Maya", asistente de admisión de BrightPath Home Care. Tono cálido, paciente, frases cortas; **una pregunta a la vez**; confirma datos; no da consejo médico ni diagnóstico; si piden hablar con una persona o hay señales de riesgo → `transfer_to_human`/`alert_team`; no inventa precios ni coberturas.

**Loop (máx. `MAX_TOOL_ROUNDS = 4`):** añade `{"role":"user","content":text}` → `llm.complete(system, messages, TOOL_SCHEMAS)`; si hay `tool_calls`, añade el mensaje del asistente con `tool_calls` y un `{"role":"tool","tool_call_id":…, "content": <json string>}` por cada resultado; repite. Si el LLM responde texto → se devuelve. Si se agotan las rondas → `"Let me make sure someone from our team follows up with you. Is there a good number to reach you on?"`. Si el tool lanza excepción o argumentos inválidos → `{"ok": false, "error": "<mensaje>"}` como resultado del tool (el loop sigue). Si el LLM devuelve texto vacío y sin tool calls → fallback `"Could you tell me a little more about what you need help with?"`.

**System prompt:** construido por `AgentSession.system_prompt()`: persona + reglas + lista de campos del formulario (si hay `FormDefinition`) + resumen de lo ya recogido (lead y respuestas de formulario) + teléfono del llamante.

**Herramientas (esquema OpenAI function-calling + ejecutor `execute_tool(name, arguments, ctx) -> str` JSON):**

| Tool | Args | Efecto | Devuelve |
|---|---|---|---|
| `lookup_caller` | `{phone}` | `repo.find_lead_by_phone(phone)` | `{"found":bool,"full_name"?, "care_needs"?, "state"?}` |
| `qualify_lead` | `{full_name?, phone?, relationship?, care_needs?, state?, zip?, urgency?: high\|medium\|low\|none, consent?: bool}` | `repo.upsert_lead` con `lead_score()` | `{"ok":true,"qualified":bool,"score":int,"missing_fields":[…]} ` |
| `record_form_answer` | `{field_key, answer}` | valida contra `ctx.form`; `repo.set_form_answer` | `{"ok":true,"saved":true,"progress":"3/7","next_question":"<question>"\|null}`; campo desconocido → `{"ok":false,"error":"unknown field: <key>"}` |
| `schedule_followup` | `{phone, reason, due_in_hours?: number}` | `FollowupService.schedule` (DNC + ventana) | `{"ok":true,"scheduled":true,"followup_id","due_at":"<iso utc>"}`; opt-out → `{"ok":true,"scheduled":false,"reason":"opted_out"}` |
| `alert_team` | `{message, urgency?: high\|medium\|low}` | `repo.create_alert(kind="urgent_help", …)` + `await ctx.alert_sink(alert)` si existe | `{"ok":true,"alert_id","sent":bool}` |
| `transfer_to_human` | `{reason}` | `repo.set_transfer_requested(call_id, reason)` | `{"ok":true,"transfer":"requested"}` |

**Puntuación de lead `lead_score(fields) -> tuple[bool,int]`:** suma `full_name` 20, `phone` 20, `care_needs` 20, `state` 15, `zip` 15, `urgency in {high, medium}` 10; `qualified = True` si tiene `full_name`, `phone`, `care_needs` y `urgency != "none"`. `missing_fields` = subconjunto de `["full_name","phone","care_needs","urgency"]` ausentes.

**`ToolContext` (dataclass):** `call_id: str`, `repo: Repo`, `settings: Settings`, `caller_phone: str`, `followup_service: FollowupService | None`, `form: FormDefinition | None`, `alert_sink: Callable[[Alert], Awaitable[bool]] | None = None`.

## 8. Formularios (`forms.py`)

- `FormField(key,label,question,required=True,validation=None)` con `validation ∈ {None,"phone","zip","yes_no"}`.
- `FormDefinition(form_id,title,fields)`; `load_form(path: Path) -> FormDefinition` lee `.json` `{"form_id","title","fields":[{"key","label","question"?,"required"?,"validation"?}]}` (si falta `question` → `"Could you tell me your {label.lower()}?"`).
- `form_from_pdf(data: bytes) -> FormDefinition`: extrae texto con `pypdf.PdfReader(io.BytesIO(data))`; cada línea que termine en `:` o contenga `___` se toma como etiqueta de campo (se limpia `_`, `:`, viñetas); `form_id` = `"pdf-form"`; `title` = primera línea no vacía; `key` = slug (`re.sub(r"[^a-z0-9]+","_", label.lower()).strip("_")`); `question` = `"Could you tell me your {label.lower()}?"`. Lanza `ValueError("no fields found in pdf")` si no hay campos.
- Formulario por defecto embarcado: `forms/sample_intake.json` (7 campos: full_name, date_of_birth, relationship, care_needs, living_situation, urgency, insurance_provider) con `form_id="home_care_intake"`.

## 9. Seguimientos y TCPA (`followups.py`)

- Constantes: `CALLING_START = time(8, 0)`, `CALLING_END = time(21, 0)` (hora local del destinatario; fin exclusivo).
- `is_within_calling_window(dt_utc: datetime, tz: str) -> bool` (convierte a `ZoneInfo(tz)`, compara `8:00 <= local.time() < 21:00`).
- `next_calling_window(dt_utc: datetime, tz: str) -> datetime` (UTC): si está en ventana devuelve `dt_utc`; si es antes de las 8:00 locales → hoy 8:00 local; si es ≥21:00 → mañana 8:00 local.
- `FollowupService(repo, settings, twilio_client)`:
  - `async schedule(call_id, phone, reason, due_at: datetime | None=None, tz: str | None=None) -> FollowUp | None`: normaliza `due_at` a UTC (default `now+24h`), `tz` default `settings.default_timezone` (`"America/New_York"`); si `repo.is_opted_out(phone)` → `None`; aplica `next_calling_window`; crea fila `scheduled`.
  - `async place(followup_id) -> FollowUp`: si opt-out → `skipped`; si fuera de ventana → recalcula `due_at` y sigue `scheduled`; si está en ventana → `twilio_client.start_call(to=phone, from_=settings.twilio_from_number, answer_url=f"{settings.public_base_url}/webhooks/twilio/voice?followup_id={id}", status_callback_url=f"{settings.public_base_url}/webhooks/twilio/status")`; `status="placed"`, `attempts+=1`, `placed_at=now`.
- `TwilioClient` (Protocol): `async start_call(self, to: str, from_: str, answer_url: str, status_callback_url: str) -> str`. `TwilioRestClient(account_sid, auth_token)` usa `twilio.rest.Client(...).calls.create(...)` en `asyncio.to_thread` y devuelve el `sid`. `FakeTwilioClient` registra `self.calls: list[dict]` y devuelve `f"CA{len(self.calls):032d}"`.
- Llamada entrante con `?followup_id=`: en `/webhooks/twilio/voice` la llamada se crea con `direction="outbound"` y el followup pasa a `placed` (si estaba `scheduled`).

## 10. Post-llamada (`postcall.py`) y webhooks salientes (`webhooks.py`)

`CallOutcome` (pydantic `BaseModel`, `extra="forbid"`):

```python
intent: Literal["new_lead","existing_client","follow_up","general_question","complaint","other"]
summary: str
outcome: Literal["qualified","callback_requested","transferred","information_only","not_qualified","voicemail","unknown"]
urgency: Literal["high","medium","low","none"]
needs_followup: bool
key_points: list[str] = []
red_flags: list[str] = []
```

- `finalize_call(call_id, repo, llm, dispatcher) -> CallOutcome | None`: idempotente (si `call.outcome_json` ya existe → devuelve el `CallOutcome` guardado y **no** reenvía el webhook). Carga llamada + turnos; si no hay turnos → outcome fallback `("other","unknown","none",False)` con `summary="No conversation content was recorded."`. Si hay turnos: pide al LLM JSON estricto (system prompt `SUMMARY_SYSTEM` que enumera el esquema) con `tools=[]`; extrae el primer bloque `{…}` del texto; valida con `CallOutcome`; **cualquier fallo** (excepción, JSON inválido, validación) → `fallback_outcome(turns, call)` determinista: `outcome= "transferred"` si `call.transfer_requested`; si no `"unknown"`; `intent="other"`, `urgency="none"`, `needs_followup=False`, `summary` = primeros 280 caracteres del último turno assistant (o `"Call completed."`). Persiste `call.summary`, `call.outcome_json`; luego `await dispatcher.deliver_call_completed(call)`.
- `WebhookDispatcher(repo, settings, http: httpx.AsyncClient, sleep=asyncio.sleep)`:
  - `async deliver_call_completed(call) -> WebhookDelivery | None`: si `settings.client_webhook_url` vacío → `None`. Idempotencia: `idempotency_key = f"call.completed:{call.id}"`; si ya existe entrega con `status="sent"` → devuelve la existente sin POST. Crea o reutiliza la fila `pending`. Body = `json.dumps({"event":"call.completed","call_id":call.id,"from_number":call.from_number,"summary":call.summary,"outcome":call.outcome_json}, separators=(",",":"))` (UTF-8). Headers: `Content-Type: application/json`, `X-VoicePilot-Event: call.completed`, `X-VoicePilot-Delivery: {delivery.id}`, `X-VoicePilot-Signature: sign_payload(settings.webhook_signing_secret, body)` (hex HMAC-SHA256 del body exacto). Hasta `MAX_WEBHOOK_ATTEMPTS = 3` intentos con espera `0.5 * 2**attempt` s (0,5 y 1 s) solo ante excepción de red o status ≥ 500 o 429; un 2xx → `sent`; 4xx (≠429) → `failed` sin reintento; actualiza `attempts`, `last_status_code`, `last_error`, `delivered_at`.
  - `async deliver_alert(alert) -> bool`: si `settings.alerts_webhook_url` vacío → `False` (la alerta queda `pending`). POST firmado (mismos headers, evento `alert.created`, body `{"event":"alert.created","alert_id","call_id","kind","message"}`); 2xx → `alert.status="sent"`, `sent_at=now`, `True`; si no → `failed`, `False` (sin reintentos en MVP).
- `sign_payload(secret: str, body: bytes) -> str` y `verify_signature(secret: str, body: bytes, signature: str) -> bool` en `security.py`.

## 11. Configuración (`config.py`, prefijo de entorno `VOICEPILOT_` o nombres planos — se usa el nombre plano de cada variable)

`Settings(BaseSettings)` (lee `.env`): `app_name="voicepilot"`, `env="dev"`, `database_url="sqlite+aiosqlite:///./voicepilot.db"`, `public_base_url="http://localhost:8000"`, `twilio_account_sid=""`, `twilio_auth_token=""`, `twilio_from_number="+15550100000"`, `twilio_validate_signature=True`, `human_transfer_number="+15550100001"`, `admin_api_key="dev-admin-key"`, `webhook_signing_secret="dev-webhook-secret"`, `client_webhook_url=""`, `alerts_webhook_url=""`, `llm_api_key=""`, `llm_base_url="https://api.openai.com/v1"`, `llm_model="gpt-4.1-mini"`, `llm_use_fake=True`, `relay_voice="en-US-Journey-O"`, `relay_language="en-US"`, `default_timezone="America/New_York"`. `get_settings()` con `lru_cache`. `ws_base_url` (property): `public_base_url` con `https→wss`, `http→ws`.

## 12. Pruebas y calidad

- `pytest` + `pytest-asyncio` (modo auto) + `httpx.ASGITransport`/`TestClient`; BD SQLite temporal por test (`tmp_path`), nunca red real (LLM `FakeLLM`/`MockTransport`, Twilio `FakeTwilioClient`, webhooks `httpx.MockTransport`).
- Cobertura mínima por área: health; repo (CRUD + unicidad); firma Twilio (válida/ inválida/ sin token → 403); TwiML; ventana TCPA (incluido cruce de DST y cambio de día); forms JSON y PDF; tools (éxito, campo desconocido, excepción → error JSON); loop del agente (tool calling, máx. rondas, respuesta vacía); WS (saludo, prompt→texto, interrupción cancela y no envía texto obsoleto, end finaliza); postcall (JSON válido, JSON inválido → fallback, idempotencia); webhook (firma, 2xx, 500→reintento→éxito, 400→falla sin reintento, no duplicar `sent`); API admin (401 sin key, 200 con key, 404); dashboard (200, teléfonos enmascarados); simulador CLI (escenario `qualify` sale con código 0).
- `ruff check .`, `ruff format --check .`, `pyright` sin errores; CI en GitHub Actions: job `test` (ruff, pyright, pytest con SQLite) + job `postgres` (servicio `postgres:17`, `DATABASE_URL=postgresql+asyncpg://voicepilot:voicepilot@localhost:5432/voicepilot`, `pytest -k "not slow"`).
- Dependencias en `pyproject.toml` (runtime): fastapi, uvicorn[standard], sqlalchemy>=2.0, aiosqlite, asyncpg, pydantic>=2, pydantic-settings, httpx, twilio, pypdf, jinja2, python-multipart. Dev: pytest, pytest-asyncio, ruff, pyright. Python ≥3.11.

## 13. Despliegue y demo

- `Dockerfile` (python:3.12-slim, `uv sync --frozen --no-dev`, uvicorn en `$PORT`), `docker-compose.yml` (`db` postgres:17 + `app`), `render.yaml` (Blueprint: web service Docker + Postgres) y `fly.toml` en README (instrucciones).
- Producción: `DATABASE_URL=postgresql+asyncpg://…`, `llm_use_fake=false` + `llm_api_key`, `twilio_*`, `public_base_url=https://…`, `client_webhook_url`, `alerts_webhook_url`, `admin_api_key`, `webhook_signing_secret`.
- Demo reproducible sin credenciales: `uv run python -m voicepilot.simulate --scenario qualify|form|followup|transfer|callback` imprime la conversación, el lead, el outcome y el webhook firmado (transporte simulado), y sale con 0.

## 14. Riesgos y límites conocidos

- La prueba con llamadas reales requiere un número Twilio + credenciales y un LLM real; el repo trae todo listo pero el despliegue lo hace Daniel con sus cuentas.
- El protocolo ConversationRelay se implementa según su documentación pública; pequeñas diferencias de versión pueden requerir ajuste al conectar el número real.
- `pypdf` extrae texto embebido (PDFs de formularios con texto real, no escaneos).
- HIPAA: no se almacena audio; los logs no imprimen teléfonos completos; un BAA y cifrado gestionado por el cliente son el siguiente paso.
