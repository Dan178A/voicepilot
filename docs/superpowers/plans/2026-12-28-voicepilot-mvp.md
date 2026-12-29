# VoicePilot MVP Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Construir VoicePilot, un servicio FastAPI desplegable que atiende llamadas de admisión de home care con Twilio ConversationRelay (agente con herramientas, formulario por PDF/JSON, seguimientos con ventana TCPA, alertas y webhooks firmados de resultado) y lo demuestra con un simulador CLI sin credenciales.

**Architecture:** FastAPI con SQLAlchemy async (SQLite en dev/tests, PostgreSQL 17 en prod). Twilio llama a webhooks firmados que devuelven TwiML `<Connect><ConversationRelay>`; un WebSocket `/ws/relay/{call_id}` recibe `setup/prompt/interrupt/dtmf/end` y usa `AgentSession` (loop de tool-calling sobre un `LLMClient` compatible con OpenAI o `FakeLLM`). Los tools escriben en el repositorio; al terminar la llamada `finalize_call` produce un `CallOutcome` y `WebhookDispatcher` lo entrega firmado, con reintentos e idempotencia.

**Tech Stack:** Python ≥3.11, FastAPI, uvicorn, SQLAlchemy 2 async (aiosqlite/asyncpg), pydantic v2 + pydantic-settings, httpx, twilio SDK, pypdf, jinja2, tzdata; pytest + pytest-asyncio, ruff, pyright; Docker, docker-compose, GitHub Actions.

**Spec:** `docs/specs/2026-12-28-voicepilot-mvp-design.md`

## Global Constraints

- Python ≥ 3.11; gestor `uv`; todos los comandos se ejecutan con `uv run …` desde la raíz del repo.
- Dependencias runtime exactas: `fastapi`, `uvicorn[standard]`, `sqlalchemy>=2.0`, `aiosqlite`, `asyncpg`, `pydantic>=2`, `pydantic-settings`, `httpx`, `twilio`, `pypdf`, `jinja2`, `python-multipart`, `tzdata`. Dev: `pytest`, `pytest-asyncio`, `ruff`, `pyright`.
- `Settings` (pydantic-settings) lee `.env`; defaults según spec §11 (`database_url="sqlite+aiosqlite:///./voicepilot.db"`, `twilio_validate_signature=True`, `llm_use_fake=True`, `admin_api_key="dev-admin-key"`, `webhook_signing_secret="dev-webhook-secret"`, `public_base_url="http://localhost:8000"`). Sin secretos reales por defecto; `.env` en `.gitignore`; `.env.example` documenta todas las variables.
- Firma Twilio: si `twilio_validate_signature` es True y la firma falta/es inválida **o** `twilio_auth_token` está vacío → HTTP **403** (fail closed). URL firmada = `public_base_url + path [+ "?" + query]`.
- API admin: header `X-API-Key`, comparación `hmac.compare_digest`; 401 `{"detail":"invalid api key"}` si falta o no coincide.
- Webhooks salientes: `X-VoicePilot-Event`, `X-VoicePilot-Delivery`, `X-VoicePilot-Signature` = hex HMAC-SHA256(secret, body exacto); idempotency key `call.completed:{call_id}`; nunca dos entregas `sent` para la misma clave; hasta 3 intentos solo ante excepción de red, 5xx o 429; 4xx (≠429) falla sin reintentar.
- TCPA: ventana de llamadas salientes 08:00 ≤ hora local < 21:00 en `timezone` del followup (default `America/New_York`); lista `opt_outs` siempre respetada; el teléfono se guarda en E.164.
- Privacidad: dashboard y API enmascaran teléfonos (`"***" + últimos 4`); los logs no imprimen teléfonos completos.
- Todo I/O externo (LLM, Twilio REST, webhooks) va detrás de clientes inyectables; los tests nunca tocan la red (FakeLLM, FakeTwilioClient, `httpx.MockTransport`).
- `ruff check .`, `ruff format --check .` y `pyright` limpios; `pytest` verde en cada tarea.
- Los tests usan SQLite temporal por test (`tmp_path`) y `Settings(_env_file=None, …)`.
- Commits pequeños por tarea con mensajes `feat: …` / `test: …` (sin push).

## Review Focus

1. **Callbacks duplicados**: un replay de `/webhooks/twilio/voice` (mismo `CallSid`), `/status` repetido, o `end` seguido de `/status=completed` no debe duplicar llamada, outcome ni entrega de webhook.
2. **Interrupción concurrente**: si el llamante interrumpe mientras el LLM genera, la tarea en curso se cancela y **no** se envía texto obsoleto ni se guarda turno `assistant` de esa respuesta.
3. **Fallo del LLM o de un tool**: JSON inválido, tool desconocido, argumentos inválidos o excepción en un tool nunca tumban el WebSocket ni la llamada: el tool devuelve `{"ok": false, "error": …}` y el agente responde con texto de reserva.
4. **Bordes de la ventana de llamadas**: hora local fuera de 8–21, cambio de día y cruce de horario de verano (DST) deben reprogramar bien; un número en opt-out nunca se llama.
5. **Configuración incompleta**: sin token de Twilio, sin API key o sin clave de LLM la app arranca igual; la seguridad falla cerrada (403/401) y `/health` refleja el estado real de los componentes.

---

### Task 1: Scaffold del proyecto, Settings, /health, Docker y CI

**Files:**
- Create: `pyproject.toml`, `.gitignore`, `.env.example`, `Dockerfile`, `docker-compose.yml`, `.github/workflows/ci.yml`, `README.md` (stub), `voicepilot/__init__.py`, `voicepilot/config.py`, `voicepilot/main.py`, `tests/__init__.py`, `tests/conftest.py`, `tests/test_health.py`

**Interfaces:**
- Consumes: nada.
- Produces: `Settings` y `get_settings()` en `voicepilot/config.py` (campos del spec §11, más property `ws_base_url -> str`); `create_app(settings: Settings | None = None, http_transport: httpx.AsyncBaseTransport | None = None) -> FastAPI` y `app = create_app()` en `voicepilot/main.py`; en lifespan `app.state.settings`, `app.state.engine` (SQLAlchemy async engine) y `app.state.sessionmaker`; fixture `settings_factory` en `tests/conftest.py`.

- [ ] **Step 1: Crear `pyproject.toml` y archivos base**

`pyproject.toml`:
```toml
[project]
name = "voicepilot"
version = "0.1.0"
description = "Production-ready voice AI agent on Twilio ConversationRelay"
requires-python = ">=3.11"
dependencies = [
  "fastapi", "uvicorn[standard]", "sqlalchemy>=2.0", "aiosqlite", "asyncpg",
  "pydantic>=2", "pydantic-settings", "httpx", "twilio", "pypdf", "jinja2",
  "python-multipart", "tzdata",
]

[dependency-groups]
dev = ["pytest", "pytest-asyncio", "ruff", "pyright"]

[tool.pytest.ini_options]
asyncio_mode = "auto"
testpaths = ["tests"]

[tool.ruff]
line-length = 100
target-version = "py311"

[tool.ruff.lint]
select = ["E", "F", "I", "B", "UP"]

[tool.pyright]
pythonVersion = "3.11"
typeCheckingMode = "basic"
exclude = ["**/node_modules", ".venv"]
```
`.gitignore`: `.venv/`, `__pycache__/`, `*.pyc`, `.pytest_cache/`, `.ruff_cache/`, `.env`, `*.db`, `*.sqlite3`, `dist/`.
`.env.example`: todas las variables de spec §11 con comentario corto y valores seguros por defecto (`TWILIO_AUTH_TOKEN=` vacío, `LLM_API_KEY=` vacío, `LLM_USE_FAKE=true`).

- [ ] **Step 2: Escribir el test de health (falla primero)**

`tests/conftest.py`:
```python
import pytest
from voicepilot.config import Settings

@pytest.fixture
def settings_factory(tmp_path):
    def _make(**overrides):
        base = {
            "database_url": f"sqlite+aiosqlite:///{tmp_path / 'test.db'}",
            "twilio_auth_token": "test-auth-token",
            "public_base_url": "https://example.test",
        }
        base.update(overrides)
        return Settings(_env_file=None, **base)
    return _make
```
`tests/test_health.py`:
```python
from fastapi.testclient import TestClient
from voicepilot.main import create_app

def test_health_reports_components(settings_factory):
    app = create_app(settings_factory())
    with TestClient(app) as client:
        r = client.get("/health")
    assert r.status_code == 200
    assert r.json() == {
        "status": "ok",
        "service": "voicepilot",
        "components": {
            "database": "ok",
            "llm": "fake",
            "twilio_signature_validation": True,
        },
    }
```
- [ ] **Step 3: Correr el test para verlo fallar**

Run: `uv sync && uv run pytest tests/test_health.py -q`
Expected: FAIL (`ModuleNotFoundError: voicepilot.config`).

- [ ] **Step 4: Implementar `config.py` y `main.py`**

`config.py`: `class Settings(BaseSettings)` con `model_config = SettingsConfigDict(env_file=".env", extra="ignore")` y los campos de spec §11; `@property def ws_base_url(self) -> str` (reemplaza prefijo `https://`→`wss://`, `http://`→`ws://`); `@lru_cache def get_settings() -> Settings`.

`main.py`:
```python
def create_app(settings: Settings | None = None, http_transport: httpx.AsyncBaseTransport | None = None) -> FastAPI:
    settings = settings or get_settings()
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        engine = create_async_engine(settings.database_url)
        app.state.settings = settings
        app.state.engine = engine
        app.state.sessionmaker = async_sessionmaker(engine, expire_on_commit=False)
        yield
        await engine.dispose()
    app = FastAPI(title="VoicePilot", lifespan=lifespan)
    @app.get("/health")
    async def health(request: Request) -> dict[str, Any]:
        db_ok = True
        try:
            async with request.app.state.engine.connect() as conn:
                await conn.execute(text("SELECT 1"))
        except Exception:
            db_ok = False
        s = request.app.state.settings
        return {"status": "ok" if db_ok else "degraded", "service": s.app_name,
                "components": {"database": "ok" if db_ok else "error",
                               "llm": "fake" if (s.llm_use_fake or not s.llm_api_key) else "configured",
                               "twilio_signature_validation": s.twilio_validate_signature}}
    return app

app = create_app()
```
- [ ] **Step 5: Correr tests, lint y typecheck**

Run: `uv sync && uv run pytest -q && uv run ruff check . && uv run ruff format --check . && uv run pyright`
Expected: 1 passed, sin errores.

- [ ] **Step 6: Añadir Docker, compose, CI y README stub**

`Dockerfile`: base `python:3.12-slim`; copia `uv` desde `ghcr.io/astral-sh/uv:latest`; copia `pyproject.toml` y `uv.lock`; `uv sync --frozen --no-dev`; copia `voicepilot/`; `EXPOSE 8000`; `CMD ["sh","-c","uv run --no-dev uvicorn voicepilot.main:app --host 0.0.0.0 --port ${PORT:-8000}"]`.
`docker-compose.yml`: `db` (`postgres:17-alpine`, `POSTGRES_USER/PASSWORD/DB=voicepilot`, puerto `5433:5432`, healthcheck `pg_isready`), `app` (build `.`, `DATABASE_URL=postgresql+asyncpg://voicepilot:voicepilot@db:5432/voicepilot`, `ports 8000:8000`, `depends_on db condition service_healthy`).
`.github/workflows/ci.yml`: en `push`/`pull_request`; job `test` (ubuntu-latest, `astral-sh/setup-uv@v5`, `uv sync`, `ruff check`, `ruff format --check`, `pyright`, `pytest`); job `postgres` (servicio `postgres:17` con las mismas credenciales, `DATABASE_URL=postgresql+asyncpg://voicepilot:voicepilot@localhost:5432/voicepilot`, `pytest`).
`README.md` (stub por ahora, se completa en Task 7): título, una línea de qué es y enlace a `docs/specs/`.

- [ ] **Step 7: Commit**

```bash
git add pyproject.toml uv.lock .gitignore .env.example Dockerfile docker-compose.yml .github README.md voicepilot tests
git commit -m "feat: scaffold voicepilot (settings, health, docker, ci)"
```

---

### Task 2: Capa de datos (modelos, engine, repositorio)

**Files:**
- Create: `voicepilot/timeutil.py`, `voicepilot/models.py`, `voicepilot/db.py`, `voicepilot/repo.py`, `tests/test_repo.py`
- Modify: `voicepilot/main.py` (llamar `init_db(engine)` en el lifespan)

**Interfaces:**
- Consumes: `Settings`, `create_app` (Task 1).
- Produces: `utcnow() -> datetime`, `ensure_utc(dt: datetime) -> datetime` (`timeutil.py`); `Base`, modelos `Call, Turn, Lead, FormAnswer, FollowUp, Alert, OptOut, WebhookDelivery` (`models.py`, columnas de spec §4); `make_engine(url: str) -> AsyncEngine`, `make_sessionmaker(engine) -> async_sessionmaker[AsyncSession]`, `init_db(engine) -> None`, `check_db(engine) -> bool`, `get_session(request: Request) -> AsyncIterator[AsyncSession]` (`db.py`); `Repo(session)` (`repo.py`) con los métodos listados abajo.

- [ ] **Step 1: Escribir los tests del repositorio (fallan primero)**

`tests/test_repo.py` (fixture `repo` con SQLite temporal + `init_db`; `try/finally await engine.dispose()`). Casos obligatorios:
```python
async def test_create_call_and_fetch_by_sid(repo):
    call = await repo.create_call("inbound", "+15551230001", "+15550100000", twilio_call_sid="CA1")
    assert call.id and call.direction == "inbound" and call.status == "queued"
    assert (await repo.get_call_by_sid("CA1")).id == call.id
    assert ensure_utc(call.started_at).tzinfo is not None

async def test_create_call_with_same_sid_reuses_call(repo):
    a = await repo.create_call("inbound", "+15551230001", "+15550100000", twilio_call_sid="CA9")
    b = await repo.create_call("inbound", "+15551230001", "+15550100000", twilio_call_sid="CA9")
    assert a.id == b.id

async def test_turns_roundtrip_in_order(repo):
    call = await repo.create_call("inbound", "+15551230001", "+15550100000")
    await repo.add_turn(call.id, "caller", "hi")
    await repo.add_turn(call.id, "assistant", "hello", interrupted=True)
    turns = await repo.list_turns(call.id)
    assert [t.role for t in turns] == ["caller", "assistant"]
    assert turns[1].interrupted is True

async def test_upsert_lead_create_then_update_maps_zip_key(repo):
    call = await repo.create_call("inbound", "+15551230001", "+15550100000")
    lead = await repo.upsert_lead(call.id, {"full_name": "Ana", "zip": "33101", "urgency": "high", "qualified": True, "score": 65})
    assert lead.zip_code == "33101" and lead.qualified is True and lead.score == 65
    lead2 = await repo.upsert_lead(call.id, {"phone": "+15551230001"})
    assert lead2.id == lead.id and lead2.full_name == "Ana" and lead2.phone == "+15551230001"
    assert (await repo.find_lead_by_phone("+15551230001")).id == lead.id

async def test_form_answers_upsert_and_dict(repo):
    call = await repo.create_call("inbound", "+15551230001", "+15550100000")
    await repo.set_form_answer(call.id, "home_care_intake", "full_name", "Ana")
    await repo.set_form_answer(call.id, "home_care_intake", "full_name", "Ana Maria")
    await repo.set_form_answer(call.id, "home_care_intake", "urgency", "high")
    assert await repo.get_form_answers(call.id, "home_care_intake") == {"full_name": "Ana Maria", "urgency": "high"}

async def test_opt_out_is_idempotent(repo):
    await repo.add_opt_out("+15557654321", "asked to stop")
    await repo.add_opt_out("+15557654321", "again")
    assert await repo.is_opted_out("+15557654321") is True
    assert await repo.is_opted_out("+15550000000") is False

async def test_delivery_lookup_by_key(repo):
    call = await repo.create_call("inbound", "+15551230001", "+15550100000")
    d = await repo.create_delivery(call.id, "call.completed", "https://crm.test/hook", {"a": 1}, f"call.completed:{call.id}")
    assert (await repo.get_delivery_by_key(f"call.completed:{call.id}")).id == d.id
    assert await repo.get_delivery_by_key("other") is None

async def test_followup_update_and_lists(repo):
    call = await repo.create_call("inbound", "+15551230001", "+15550100000")
    fu = await repo.create_followup(call.id, "+15551230001", "callback", utcnow(), "America/New_York")
    upd = await repo.update_followup(fu.id, status="placed", attempts=fu.attempts + 1)
    assert upd.status == "placed" and upd.attempts == 1
    await repo.create_alert(call.id, "urgent_help", "needs help")
    await repo.create_alert(call.id, "other", "x")
    assert len(await repo.list_alerts(call.id)) == 2 and len(await repo.list_alerts()) == 2
    assert len(await repo.list_calls()) == 1

async def test_set_transfer_and_outcome(repo):
    call = await repo.create_call("inbound", "+15551230001", "+15550100000")
    c2 = await repo.set_transfer_requested(call.id, "caller asked for a human")
    assert c2.transfer_requested is True and c2.handoff_reason == "caller asked for a human"
    c3 = await repo.set_outcome(call.id, "summary text", {"outcome": "transferred"})
    assert c3.summary == "summary text" and c3.outcome_json == {"outcome": "transferred"}
```
- [ ] **Step 2: Correr y verlo fallar**

Run: `uv run pytest tests/test_repo.py -q`
Expected: FAIL (`ModuleNotFoundError: voicepilot.models`).

- [ ] **Step 3: Implementar `timeutil.py`, `models.py`, `db.py`, `repo.py`**

- `timeutil.py`: `utcnow() -> datetime` (aware UTC) y `ensure_utc(dt)` (si `tzinfo is None` → `dt.replace(tzinfo=timezone.utc)`).
- `models.py`: `Base(DeclarativeBase)`; tablas/columnas de spec §4 (PKs enteras autoincrementales salvo `calls.id` que es `str` UUID generado con `uuid4().hex`; FKs `ondelete="CASCADE"` opcional; `unique=True` en `calls.twilio_call_sid`, `leads.call_id`, `(form_answers.call_id, form_answers.form_id, form_answers.field_key)`, `opt_outs.phone`, `webhook_deliveries.idempotency_key`).
- `db.py`: `make_engine(url)` = `create_async_engine(url)`; `make_sessionmaker(engine)` = `async_sessionmaker(engine, expire_on_commit=False)`; `init_db(engine)` = `async with engine.begin() as conn: await conn.run_sync(Base.metadata.create_all)`; `check_db(engine)` = `SELECT 1` en try/except → bool; `get_session(request)` = `async with request.app.state.sessionmaker() as session: yield session`.
- `repo.py`: `class Repo` (recibe `AsyncSession`; cada método hace `await self.session.commit()` y `refresh` cuando devuelve una fila). Métodos exactos:
  `create_call(direction, from_number, to_number, twilio_call_sid=None) -> Call` (si `twilio_call_sid` ya existe devuelve la existente); `get_call(call_id) -> Call | None`; `get_call_by_sid(sid) -> Call | None`; `update_call_status(call_id, status, ended_at=None) -> Call | None`; `set_transfer_requested(call_id, reason) -> Call | None`; `set_outcome(call_id, summary, outcome: dict) -> Call | None`; `add_turn(call_id, role, text, interrupted=False) -> Turn`; `list_turns(call_id) -> list[Turn]` (orden `id` asc); `upsert_lead(call_id, fields: dict) -> Lead` (claves aceptadas: `full_name, phone, relationship, care_needs, state, zip→zip_code, urgency, consent, qualified, score`; ignora desconocidas); `get_lead(call_id) -> Lead | None`; `find_lead_by_phone(phone) -> Lead | None` (el más reciente); `set_form_answer(call_id, form_id, field_key, answer) -> FormAnswer` (upsert); `get_form_answers(call_id, form_id) -> dict[str, str]`; `create_followup(call_id, phone, reason, due_at, timezone) -> FollowUp`; `get_followup(followup_id) -> FollowUp | None`; `update_followup(followup_id, **fields) -> FollowUp | None`; `create_alert(call_id, kind, message) -> Alert`; `set_alert_status(alert_id, status, sent_at=None) -> Alert | None`; `list_alerts(call_id: str | None = None) -> list[Alert]`; `is_opted_out(phone) -> bool`; `add_opt_out(phone, reason="") -> OptOut` (idempotente); `create_delivery(call_id, event, url, payload: dict, idempotency_key) -> WebhookDelivery`; `get_delivery_by_key(key) -> WebhookDelivery | None`; `update_delivery(delivery_id, **fields) -> WebhookDelivery | None`; `list_deliveries(call_id) -> list[WebhookDelivery]`; `list_calls(limit=50) -> list[Call]` (más recientes primero); `list_leads() -> list[Lead]`.
- `main.py`: en lifespan, tras crear el engine, `await init_db(engine)`.

- [ ] **Step 4: Correr tests y Checks**

Run: `uv run pytest -q && uv run ruff check . && uv run ruff format --check . && uv run pyright`
Expected: todo PASS.

- [ ] **Step 5: Commit**

```bash
git add voicepilot/timeutil.py voicepilot/models.py voicepilot/db.py voicepilot/repo.py voicepilot/main.py tests/test_repo.py
git commit -m "feat: add async data layer and repository"
```

---

### Task 3: Seguridad (firma Twilio, API key, HMAC) y webhooks de Twilio

**Files:**
- Create: `voicepilot/security.py`, `voicepilot/twilio_webhooks.py`, `tests/test_security.py`, `tests/test_twilio_webhooks.py`
- Modify: `voicepilot/main.py` (incluir el router)

**Interfaces:**
- Consumes: `Settings`, `Repo`, `create_app`, `init_db` (Tasks 1–2).
- Produces: `security.validate_twilio_signature(url, params, signature, auth_token) -> bool`, `security.sign_payload(secret: str, body: bytes) -> str`, `security.verify_signature(secret, body, signature) -> bool`, `security.require_api_key(request, x_api_key=None) -> None`; `twilio_webhooks.router` (`prefix="/webhooks/twilio"`) con `POST /voice`, `POST /connect/{call_id}`, `POST /status`; builders `build_relay_twiml(call_id, ws_base, action_url, voice, language) -> str`, `build_transfer_twiml(to_number) -> str`, `build_hangup_twiml() -> str`.

- [ ] **Step 1: Tests de seguridad y webhooks (fallan primero)**

`tests/test_security.py`:
```python
from twilio.request_validator import RequestValidator
from voicepilot.security import sign_payload, validate_twilio_signature, verify_signature

URL = "https://example.test/webhooks/twilio/voice"

def _sig(token, params):
    return RequestValidator(token).compute_signature(URL, params)

def test_twilio_signature_valid_and_invalid():
    params = {"CallSid": "CA1", "From": "+15551230001", "To": "+15550100000"}
    assert validate_twilio_signature(URL, params, _sig("tok", params), "tok") is True
    assert validate_twilio_signature(URL, params, "bad", "tok") is False

def test_twilio_signature_fails_closed_without_token():
    params = {"CallSid": "CA1"}
    assert validate_twilio_signature(URL, params, "anything", "") is False

def test_hmac_sign_and_verify():
    body = b'{"event":"call.completed"}'
    sig = sign_payload("s3cret", body)
    assert verify_signature("s3cret", body, sig) is True
    assert verify_signature("s3cret", body + b" ", sig) is False
```
`tests/test_twilio_webhooks.py` — helper `post_form(client, path, params, token="test-auth-token", base="https://example.test")` que firma con `RequestValidator(token).compute_signature(base + path, params)` y envía `X-Twilio-Signature`; casos:
```python
def test_voice_rejects_invalid_signature(settings_factory):
    # sin header o con firma mala → 403 y no crea llamada

def test_voice_returns_connect_conversation_relay(settings_factory):
    # params {"CallSid":"CA100","From":"+15551230001","To":"+15550100000"}
    # 200, content-type application/xml
    # "<Response><Connect action=\"https://example.test/webhooks/twilio/connect/" in text
    # "<ConversationRelay url=\"wss://example.test/ws/relay/" in text
    # voice="en-US-Journey-O" language="en-US"
    # y en BD: 1 call con twilio_call_sid="CA100", direction="inbound"

def test_voice_replay_same_callsid_is_idempotent(settings_factory):
    # dos POST /voice idénticos → misma call (1 fila), mismo action url

def test_missing_auth_token_fails_closed(settings_factory):
    # settings_factory(twilio_auth_token="") + cualquier firma → 403

def test_connect_transfers_to_human_when_requested(settings_factory):
    # crear call con set_transfer_requested; POST /connect/{id} firmado →
    # 200, "<Response><Dial>+15550100001</Dial></Response>", call.status == "transferred"

def test_connect_hangs_up_and_completes(settings_factory):
    # POST /connect/{id} sin transfer → "<Response><Hangup/></Response>", status "completed"

def test_status_callback_updates_by_sid_idempotently(settings_factory):
    # /voice crea call; POST /status {"CallSid":"CA100","CallStatus":"in-progress"} → 204, status in_progress
    # POST /status {"CallStatus":"completed"} dos veces → 204; status completed; ended_at no crece en el segundo

def test_status_unknown_sid_is_no_content(settings_factory):
    # POST /status con CallSid inexistente → 204
```
- [ ] **Step 2: Correr y ver fallar**

Run: `uv run pytest tests/test_security.py tests/test_twilio_webhooks.py -q`
Expected: FAIL (módulos inexistentes).

- [ ] **Step 3: Implementar `security.py` y `twilio_webhooks.py`**

- `security.py` como se describe en Interfaces. `require_api_key(request: Request, x_api_key: str | None = Header(default=None, alias="X-API-Key")) -> None`: lee `request.app.state.settings.admin_api_key`; si vacío o `not hmac.compare_digest(x_api_key or "", key)` → `raise HTTPException(status_code=401, detail="invalid api key")`.
- `twilio_webhooks.py`:
  - Helper `_verify(request: Request, params: dict[str, str]) -> bool`: `s = request.app.state.settings`; si `not s.twilio_validate_signature` → True; url = `f"{s.public_base_url}{request.url.path}" + (f"?{request.url.query}" if request.url.query else "")`; `return validate_twilio_signature(url, params, request.headers.get("X-Twilio-Signature", ""), s.twilio_auth_token)`. Params = `{k: str(v) for k, v in (await request.form()).items()}`. No verificado → `Response(status_code=403)`.
  - TwiML: `build_relay_twiml` devuelve `f'<Response><Connect action="{action_url}"><ConversationRelay url="{ws_base}/ws/relay/{call_id}" voice="{voice}" language="{language}" /></Connect></Response>'`; `build_transfer_twiml(to)` = `f"<Response><Dial>{to}</Dial></Response>"`; `build_hangup_twiml()` = `"<Response><Hangup/></Response>"`. Respuestas con `media_type="application/xml"`.
  - `/voice`: valida firma; crea/reutiliza call con `repo.create_call(direction="outbound" if followup_id else "inbound", from_number=params["From"], to_number=params["To"], twilio_call_sid=params.get("CallSid"))`; si `followup_id` y el followup está `scheduled` → `repo.update_followup(followup_id, status="placed")`; responde TwiML con `action_url=f"{s.public_base_url}/webhooks/twilio/connect/{call.id}"`, `ws_base=s.ws_base_url`.
  - `/connect/{call_id}`: valida firma; si no existe la call → 404; si `call.transfer_requested` → estado `transferred` + `build_transfer_twiml(s.human_transfer_number)`; si no → estado `completed` con `ended_at=utcnow()` + `build_hangup_twiml()`.
  - `/status`: valida firma; mapa `{"queued":"queued","ringing":"queued","in-progress":"in_progress","completed":"completed","failed":"failed","busy":"failed","no-answer":"failed","canceled":"failed"}`; busca por `CallSid`; si existe y el estado actual es distinto al nuevo → `update_call_status(call_id, mapped, ended_at=utcnow() if mapped in {"completed","failed"} and call.ended_at is None else call.ended_at)`; responde `Response(status_code=204)`. (La finalización post-llamada se conecta en Task 6.)
- `main.py`: `app.include_router(twilio_webhooks.router)`.

- [ ] **Step 4: Correr tests y checks**

Run: `uv run pytest -q && uv run ruff check . && uv run ruff format --check . && uv run pyright`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add voicepilot/security.py voicepilot/twilio_webhooks.py voicepilot/main.py tests/test_security.py tests/test_twilio_webhooks.py
git commit -m "feat: twilio webhooks with signature validation and twiml"
```

---

### Task 4: LLM, formularios (JSON/PDF), cliente Twilio y seguimientos con ventana TCPA

**Files:**
- Create: `voicepilot/llm.py`, `voicepilot/forms.py`, `voicepilot/forms/sample_intake.json`, `voicepilot/twilio_client.py`, `voicepilot/followups.py`, `tests/test_llm.py`, `tests/test_forms.py`, `tests/test_followups.py`
- Modify: `pyproject.toml` (si falta, añadir `tzdata` a runtime deps e incluir `voicepilot/forms/*.json` como package data)

**Interfaces:**
- Consumes: `Settings`, `Repo`, `utcnow`, `ensure_utc`.
- Produces: `llm.LLMError`, `llm.ToolCall(id: str, name: str, arguments: dict)`, `llm.LLMReply(text: str | None, tool_calls: list[ToolCall])`, `llm.LLMClient` (Protocol con `async def complete(self, system: str, messages: list[dict], tools: list[dict]) -> LLMReply`), `llm.OpenAICompatibleLLM(base_url, api_key, model, http: httpx.AsyncClient, timeout=30.0)`, `llm.FakeLLM(replies: list[LLMReply] | None = None, delay: float = 0.0)` (atributo `calls: list[dict]`), `llm.build_llm(settings: Settings, http: httpx.AsyncClient) -> LLMClient`; `forms.FormField`, `forms.FormDefinition`, `forms.load_form(path) -> FormDefinition`, `forms.form_from_pdf(data: bytes) -> FormDefinition`, constante `forms.SAMPLE_FORM_PATH: Path`; `twilio_client.TwilioClient` (Protocol `async start_call(to, from_, answer_url, status_callback_url) -> str`), `twilio_client.TwilioRestClient(account_sid, auth_token)`, `twilio_client.FakeTwilioClient` (atributo `calls: list[dict]`); `followups.CALLING_START = time(8,0)`, `CALLING_END = time(21,0)`, `is_within_calling_window(dt_utc, tz) -> bool`, `next_calling_window(dt_utc, tz) -> datetime`, `FollowupService(repo, settings, twilio_client)` con `async schedule(call_id, phone, reason, due_at=None, tz=None) -> FollowUp | None` y `async place(followup_id) -> FollowUp`.

- [ ] **Step 1: Tests (fallan primero)**

`tests/test_llm.py` (usa `httpx.MockTransport`; nunca red):
```python
async def test_openai_compatible_parses_tool_call_and_text():
    # handler devuelve message {"content": None, "tool_calls":[{"id":"c1","type":"function","function":{"name":"qualify_lead","arguments":"{\"full_name\":\"Ana\"}"}}]}
    # → reply.tool_calls[0] == ToolCall("c1","qualify_lead",{"full_name":"Ana"}) y reply.text is None
    # segundo caso: message {"content":"Hi there"} → LLMReply(text="Hi there", tool_calls=[])
    # verificar en el request: payload["model"], messages[0] == {"role":"system","content": system}, "tools" presente cuando se pasan tools

async def test_openai_compatible_raises_llm_error_on_http_error():
    # handler 500 → pytest.raises(LLMError)

async def test_fake_llm_pops_script_and_records_calls():
    # FakeLLM([a, b]) → complete() devuelve a, luego b, luego default ("Is there anything else I can help you with?")
    # len(fake.calls) == 3 y fake.calls[0] tiene system/messages/tools

def test_build_llm_returns_fake_without_key():
    # settings llm_use_fake=True o llm_api_key="" → isinstance(FakeLLM); con llm_use_fake=False y api_key="k" → OpenAICompatibleLLM
```
`tests/test_forms.py`:
```python
def test_load_sample_intake_json():
    form = load_form(SAMPLE_FORM_PATH)
    assert form.form_id == "home_care_intake"
    assert [f.key for f in form.fields][:2] == ["full_name", "date_of_birth"]
    assert len(form.fields) == 7
    assert all(f.question for f in form.fields)

def _tiny_pdf(lines: list[str]) -> bytes:
    # PDF 1.4 mínimo con un content stream: BT /F1 12 Tf 72 720 Td (line1) Tj 0 -18 Td (line2) Tj ET
    # con xref correcto (construir con offsets) — debe ser legible por pypdf.PdfReader(BytesIO(data))

def test_form_from_pdf_extracts_fields():
    data = _tiny_pdf(["Home Care Intake Form", "Patient full name: ______", "Date of birth: ______", "Primary care needs: ______"])
    form = form_from_pdf(data)
    assert form.title == "Home Care Intake Form"
    assert [f.key for f in form.fields] == ["patient_full_name", "date_of_birth", "primary_care_needs"]
    assert form.fields[1].question == "Could you tell me your date of birth?"

def test_form_from_pdf_without_fields_raises():
    with pytest.raises(ValueError, match="no fields found in pdf"):
        form_from_pdf(_tiny_pdf(["Just a title", "no labels here"]))
```
`tests/test_followups.py` (tz con `ZoneInfo`; requiere `tzdata` en Windows):
```python
def test_calling_window_edges_and_dst():
    # 2026-01-14 14:00 UTC = 9:00 EST → True ; 2026-01-14 02:00 UTC = 21:00 EST (víspera) → False
    # 2026-01-14 12:59 UTC = 7:59 EST → False ; 2026-01-15 01:59 UTC = 20:59 EST → True
    # 2026-07-15 11:30 UTC = 7:30 EDT → False ; 2026-07-15 12:30 UTC = 8:30 EDT → True
    for dt, expected in [...]: assert is_within_calling_window(dt, "America/New_York") is expected

def test_next_calling_window_moves_forward():
    # 2026-01-14 03:00 UTC (22:00 EST del 13) → 2026-01-14 13:00 UTC
    # 2026-01-14 11:00 UTC (6:00 EST) → 2026-01-14 13:00 UTC
    # 2026-01-14 15:00 UTC (ya en ventana) → mismo instante

async def test_schedule_respects_opt_out_and_window(repo, settings_factory):
    # servicio = FollowupService(repo, settings_factory(), FakeTwilioClient())
    # due_at 2026-01-14 03:00 UTC → se guarda reprogramado a 13:00 UTC, status "scheduled", timezone "America/New_York"
    # teléfono en opt_outs → schedule(...) is None y no crea fila

async def test_place_within_window_calls_twilio_and_marks_placed(repo, settings_factory):
    # crea followup con due_at en ventana; await service.place(id)
    # fake.calls[0]["to"] == phone ; "answer_url" contiene "/webhooks/twilio/voice?followup_id=" + str(id); "from_" == settings.twilio_from_number
    # fu.status == "placed", attempts == 1, placed_at not None

async def test_place_outside_window_reschedules_and_opted_out_skips(repo, settings_factory):
    # due_at fuera de ventana (forzar update_followup) → place no llama a Twilio, status sigue "scheduled", due_at movido a 13:00 UTC
    # opt-out → place marca "skipped"
```
- [ ] **Step 2: Correr y ver fallar**: `uv run pytest tests/test_llm.py tests/test_forms.py tests/test_followups.py -q`

- [ ] **Step 3: Implementar**

- `llm.py` según Interfaces: `OpenAICompatibleLLM.complete` hace `POST {base_url.rstrip('/')}/chat/completions` con `json={"model": model, "messages": [{"role": "system", "content": system}, *messages], "temperature": 0.3, **({"tools": tools, "tool_choice": "auto"} if tools else {})}` y header `Authorization: Bearer {api_key}`; status ≥ 400 o JSON inválido → `LLMError`. Parseo de `choices[0].message`: `content` → texto; `tool_calls[*]` → `ToolCall(id, function.name, json.loads(function.arguments or "{}") con fallback {})`. `FakeLLM.complete` duerme `delay`, registra `{"system","messages","tools"}` en `self.calls` y hace `pop(0)` o devuelve `LLMReply("Is there anything else I can help you with?", [])`. `build_llm(settings, http)`: fake si `settings.llm_use_fake or not settings.llm_api_key`.
- `forms.py` según spec §8. `SAMPLE_FORM_PATH = Path(__file__).parent / "forms" / "sample_intake.json"`. `sample_intake.json`: `form_id="home_care_intake"`, `title="Home Care Intake"`, campos en este orden con `question` en inglés: `full_name` ("May I start with your full name?"), `date_of_birth` ("What is your date of birth?"), `relationship` ("Are you calling for yourself or for a family member?", validation "yes_no" no: dejar None), `care_needs` ("What kind of help does the person need at home?"), `living_situation` ("Do they live alone or with someone?"), `urgency` ("How soon do they need care — right away, this week, or just planning ahead?"), `insurance_provider` ("Do they have health insurance? If so, which provider?").
- `twilio_client.py`: `TwilioRestClient.start_call` → `await asyncio.to_thread(self._client.calls.create, to=to, from_=from_, url=answer_url, status_callback=status_callback_url)` y devuelve `sid`; `FakeTwilioClient.start_call` añade `{"to","from_","answer_url","status_callback_url"}` a `self.calls` y devuelve `f"CA{len(self.calls):032d}"`.
- `followups.py` según Interfaces y spec §9. `next_calling_window`: con `local = dt_utc.astimezone(ZoneInfo(tz))`; si en ventana → `dt_utc` (como UTC aware); si `local.time() < CALLING_START` → `datetime.combine(local.date(), CALLING_START, tzinfo=local.tzinfo)`; si no → `datetime.combine(local.date() + timedelta(days=1), CALLING_START, tzinfo=local.tzinfo)`; devolver `.astimezone(timezone.utc)`. `schedule`: `due = ensure_utc(due_at or utcnow() + timedelta(hours=24))`; `tz = tz or settings.default_timezone`; si `await repo.is_opted_out(phone)` → `None`; `due = next_calling_window(due, tz)`; `repo.create_followup(...)`. `place`: como spec §9.

- [ ] **Step 4: Correr tests y checks**: `uv run pytest -q && uv run ruff check . && uv run ruff format --check . && uv run pyright`

- [ ] **Step 5: Commit**

```bash
git add voicepilot/llm.py voicepilot/forms.py voicepilot/forms/sample_intake.json voicepilot/twilio_client.py voicepilot/followups.py tests/test_llm.py tests/test_forms.py tests/test_followups.py pyproject.toml uv.lock
git commit -m "feat: llm adapter, forms (json/pdf), twilio client and tcpa followups"
```

---

### Task 5: Herramientas del agente y `AgentSession`

**Files:**
- Create: `voicepilot/tools.py`, `voicepilot/agent.py`, `tests/test_tools.py`, `tests/test_agent.py`

**Interfaces:**
- Consumes: `Repo`, `LLMClient/ToolCall/LLMReply/FakeLLM`, `FormDefinition/FormField/load_form`, `FollowupService`, `Alert`, `Call`, `Settings`.
- Produces: `tools.lead_score(fields: dict) -> tuple[bool, int]`, `tools.TOOL_SCHEMAS: list[dict]` (nombres `lookup_caller`, `qualify_lead`, `record_form_answer`, `schedule_followup`, `alert_team`, `transfer_to_human`), `tools.ToolContext(call_id: str, repo: Repo, settings: Settings, caller_phone: str, followup_service: FollowupService | None = None, form: FormDefinition | None = None, alert_sink: Callable[[Alert], Awaitable[bool]] | None = None)`, `tools.execute_tool(name: str, arguments: dict, ctx: ToolContext) -> str` (JSON); `agent.MAX_TOOL_ROUNDS = 4`, `agent.GREETING`, `agent.FALLBACK_TOOL_LIMIT`, `agent.FALLBACK_EMPTY` (textos exactos del spec §6–§7), `agent.AgentSession(call: Call, repo: Repo, llm: LLMClient, settings: Settings, ctx: ToolContext, form: FormDefinition | None = None)` con `messages: list[dict]`, `async system_prompt() -> str`, `async respond(user_text: str) -> str`.

- [ ] **Step 1: Tests (fallan primero)**

`tests/test_tools.py`: `lead_score` exacto (`{"full_name":"A","phone":"+1","care_needs":"x","state":"FL","zip":"33101","urgency":"high"}` → `(True, 100)`; sin `urgency` → `qualified False`; `urgency="none"` → `qualified False`); nombres de `TOOL_SCHEMAS` == los 6; `execute_tool("nope", {}, ctx)` → `json.loads(...) == {"ok": False, "error": "unknown tool: nope"}`; `qualify_lead` crea lead con `qualified/score` y devuelve `missing_fields`; `record_form_answer` con `load_form(SAMPLE_FORM_PATH)`: primera respuesta → `{"ok": True, "saved": True, "progress": "1/7", "next_question": "What is your date of birth?"}`; campo desconocido → `{"ok": False, "error": "unknown field: nope"}`; `schedule_followup` con servicio real → scheduled True; número en opt-out → `{"ok": True, "scheduled": False, "reason": "opted_out"}`; `alert_team` crea alerta y llama `alert_sink` (stub async devuelve True → `"sent": True`; sin sink → `"sent": False`); `transfer_to_human` → call.transfer_requested True; argumentos inválidos (`qualify_lead` con `urgency="banana"`) → `{"ok": False, "error": …}` sin excepción; una excepción dentro del repo (`monkeypatch.setattr(repo, "upsert_lead", boom)`) → `{"ok": False, "error": …}`.

`tests/test_agent.py` (usa `repo` + `settings_factory` + `FakeLLM`):
```python
async def test_respond_qualifies_lead_through_tool_loop(repo, settings_factory):
    # call = repo.create_call(...); form = load_form(SAMPLE_FORM_PATH)
    # llm = FakeLLM([LLMReply(None, [ToolCall("c1","qualify_lead", {...todos los campos... "urgency":"high","consent":True})]), LLMReply("Thanks Ana, someone will call you shortly.", [])])
    # session = AgentSession(call, repo, llm, settings, ToolContext(call_id=call.id, repo=repo, settings=settings, caller_phone=call.from_number, form=form), form=form)
    # reply == "Thanks Ana, someone will call you shortly."
    # lead = await repo.get_lead(call.id): qualified is True
    # llm.calls[0]["tools"] nombres == los 6; el segundo request trae un mensaje {"role":"tool","tool_call_id":"c1"}
    # el system prompt contiene "BrightPath Home Care" y el teléfono del llamante

async def test_form_flow_advances_and_unknown_field_recovers(repo, settings_factory):
    # reply1 tool record_form_answer full_name; reply2 tool record_form_answer "bogus"; reply3 texto final
    # el mensaje tool del turno 2-3 contiene {"ok": False, "error": "unknown field: bogus"}
    # y las respuestas del formulario en repo tienen full_name

async def test_max_tool_rounds_returns_fallback(repo, settings_factory):
    # FakeLLM con 10 replies de tool_call → respond() == FALLBACK_TOOL_LIMIT y len(llm.calls) == 4

async def test_empty_llm_reply_returns_fallback_and_llm_error_in_respond():
    # FakeLLM([LLMReply(None, [])]) → FALLBACK_EMPTY
    # FakeLLM que lanza LLMError → pytest.raises(LLMError) (el WS decide el texto de reserva)
```
- [ ] **Step 2: Correr y ver fallar**: `uv run pytest tests/test_tools.py tests/test_agent.py -q`

- [ ] **Step 3: Implementar `tools.py` y `agent.py`**

- `tools.py`: `lead_score` según spec §7. Validación de argumentos con modelos pydantic `extra="ignore"`: `QualifyArgs(full_name: str|None=None, phone: str|None=None, relationship: str|None=None, care_needs: str|None=None, state: str|None=None, zip: str|None=None, urgency: Literal["high","medium","low","none"]="none", consent: bool=False)`, `FormAnswerArgs(field_key: str, answer: str)`, `FollowupArgs(phone: str, reason: str, due_in_hours: float = 24.0)`, `AlertArgs(message: str, urgency: Literal["high","medium","low"]="medium")`, `TransferArgs(reason: str)`, `LookupArgs(phone: str)`. `execute_tool` envuelve todo en `try/except ValidationError` → `{"ok": False, "error": str(e)}` y `except Exception as e` → `{"ok": False, "error": f"tool failed: {e}"}`; resultado siempre `json.dumps(...)`. `schedule_followup`: `due_at = utcnow() + timedelta(hours=args.due_in_hours)`; si `ctx.followup_service is None` → `{"ok": False, "error": "followups unavailable"}`; `fu = await ctx.followup_service.schedule(ctx.call_id, args.phone, args.reason, due_at=due_at)`; si `None` → `opted_out`. `alert_team`: `alert = await ctx.repo.create_alert(ctx.call_id, "urgent_help", args.message)`; si `ctx.alert_sink` → `sent = await ctx.alert_sink(alert)` (si `sent` → `repo.set_alert_status(alert.id, "sent", utcnow())`) else False; devuelve `{"ok": True, "alert_id": alert.id, "sent": sent}`. `transfer_to_human`: `repo.set_transfer_requested(ctx.call_id, args.reason)` → `{"ok": True, "transfer": "requested"}`. `record_form_answer`: si `ctx.form is None` → `{"ok": False, "error": "no form loaded"}`; busca `field_key` en `ctx.form.fields`; si no está → error `unknown field: {key}`; `repo.set_form_answer(ctx.call_id, ctx.form.form_id, key, answer)`; `answers = await repo.get_form_answers(...)`; `progress = f"{len(answers)}/{len(ctx.form.fields)}"`; `next_field` = siguiente campo del form cuyo key no esté en answers; `{"ok": True, "saved": True, "progress": progress, "next_question": next_field.question if next_field else None}`. `TOOL_SCHEMAS`: formato OpenAI `{"type":"function","function":{"name","description","parameters":{"type":"object","properties":{...},"required":[...]}}}` con propiedades y required coherentes con los modelos pydantic.
- `agent.py`: `System prompt`: persona Maya (asistente de admisión de BrightPath Home Care, cálida y paciente, frases cortas, una pregunta a la vez, confirmar datos, sin consejo médico, sin inventar precios; usar `transfer_to_human` si piden persona o hay riesgo; usar `alert_team` si alguien necesita ayuda urgente), `Caller phone: {caller_phone}`, lista de campos del formulario si `form` (`key — question`), y `Collected so far:` con el lead y `form_answers` actuales. `respond`: añade mensaje user; bucle `for _ in range(MAX_TOOL_ROUNDS)` con `llm.complete(system=await self.system_prompt(), messages=self.messages, tools=TOOL_SCHEMAS)`; si `reply.tool_calls`: añade `{"role":"assistant","content": reply.text or "", "tool_calls":[{ "id","type":"function","function":{"name","arguments": json.dumps(arguments)}}…]}`; por cada tool call `result = await execute_tool(...)` y `{"role":"tool","tool_call_id": tc.id, "content": result}`; `continue`. Si no hay tool calls: `text = (reply.text or "").strip()`; si vacío → `return FALLBACK_EMPTY` (añade el mensaje assistant); si no, añade el assistant y `return text`. Tras el bucle → añade assistant FALLBACK_TOOL_LIMIT y devuelve.

- [ ] **Step 4: Correr tests y checks**: `uv run pytest -q && uv run ruff check . && uv run ruff format --check . && uv run pyright`

- [ ] **Step 5: Commit**

```bash
git add voicepilot/tools.py voicepilot/agent.py tests/test_tools.py tests/test_agent.py
git commit -m "feat: agent tools and tool-calling session"
```

---

### Task 6: WebSocket de ConversationRelay, post-llamada y webhooks firmados

**Files:**
- Create: `voicepilot/webhooks.py`, `voicepilot/postcall.py`, `voicepilot/relay.py`, `tests/test_webhooks.py`, `tests/test_postcall.py`, `tests/test_relay.py`
- Modify: `voicepilot/main.py` (servicios en `app.state`, incluir `relay.router`, construir `http`, `llm`, `twilio_client`, `dispatcher` en el lifespan y cerrar `http`; `/status` dispara `finalize_call`), `tests/test_twilio_webhooks.py` (nuevo caso de finalización en `/status`)

**Interfaces:**
- Consumes: todo lo anterior (`Repo`, `FakeLLM/LLMClient/build_llm`, `FollowupService`, `FakeTwilioClient/TwilioRestClient`, `AgentSession/ToolContext/GREETING`, `security.sign_payload`, `load_form`).
- Produces: `webhooks.WebhookDispatcher(repo, settings, http: httpx.AsyncClient, sleep=asyncio.sleep)` con `async deliver_call_completed(call: Call, payload: dict) -> WebhookDelivery | None` y `async deliver_alert(alert: Alert) -> bool`; `webhooks.MAX_WEBHOOK_ATTEMPTS = 3`; `postcall.CallOutcome`, `postcall.SUMMARY_SYSTEM`, `postcall.fallback_outcome(turns, call) -> CallOutcome`, `postcall.parse_outcome(text: str) -> CallOutcome | None`, `postcall.finalize_call(call_id, repo, llm, dispatcher) -> CallOutcome | None`; `relay.router` con `@router.websocket("/ws/relay/{call_id}")`; en `app.state`: `settings`, `engine`, `sessionmaker`, `http`, `llm`, `twilio_client`, `dispatcher`, `followup_service`.

- [ ] **Step 1: Tests (fallan primero)**

`tests/test_webhooks.py`:
```python
async def test_deliver_call_completed_signs_and_skips_duplicates(repo, settings_factory):
    # settings client_webhook_url="https://crm.test/hook"; MockTransport captura requests y devuelve 200
    # dispatcher = WebhookDispatcher(repo, settings, httpx.AsyncClient(transport=mock), sleep=noop)
    # d = await dispatcher.deliver_call_completed(call, {"outcome": "qualified"}); d.status == "sent", d.attempts == 1
    # request: header X-VoicePilot-Event == "call.completed"; X-VoicePilot-Delivery == str(d.id)
    # verify_signature(settings.webhook_signing_secret, request.content, request.headers["X-VoicePilot-Signature"]) is True
    # segunda llamada → devuelve la misma entrega y NO hay segundo POST (len(seen) == 1)

async def test_deliver_retries_5xx_then_succeeds(repo, settings_factory):
    # MockTransport: 500, 500, 200 → d.status == "sent", d.attempts == 3, len(seen) == 3
    # sleeps registrados == [0.5, 1.0]

async def test_deliver_4xx_fails_without_retry(repo, settings_factory):
    # 400 → d.status == "failed", attempts == 1, last_status_code == 400, len(seen) == 1, sleeps == []

async def test_deliver_returns_none_without_url_and_alert_delivery(repo, settings_factory):
    # client_webhook_url="" → None (sin filas de entrega)
    # alerts_webhook_url="" → deliver_alert returns False y alerta queda "pending"
    # alerts_webhook_url="https://alerts.test/hook" + MockTransport 200 → True, alert.status == "sent", sent_at not None
```
`tests/test_postcall.py`:
```python
def test_parse_outcome_finds_json_in_code_fence_and_rejects_invalid():
    # texto "```json\n{...válido...}\n```" → CallOutcome válido
    # texto sin JSON o con campo inválido (outcome "maybe") → None

async def test_finalize_call_uses_llm_and_is_idempotent(repo, settings_factory):
    # call con 2 turnos; FakeLLM([LLMReply('{"intent":"new_lead","summary":"Ana needs help","outcome":"qualified","urgency":"high","needs_followup":true,"key_points":["k"],"red_flags":[]}', [])])
    # dispatcher con MockTransport 200 y client_webhook_url; outcome = await finalize_call(...)
    # outcome.outcome == "qualified"; call.outcome_json["summary"] == "Ana needs help"; delivery sent (1)
    # segunda llamada a finalize_call → mismo outcome, llm.calls sin crecer, entregas siguen en 1 (list_deliveries)

async def test_finalize_falls_back_when_llm_fails_or_returns_garbage(repo, settings_factory):
    # FakeLLM([LLMReply("not json", [])]) → outcome determinista: intent "other", outcome "unknown", urgency "none", needs_followup False, summary == últimos 280 chars del último turno assistant
    # call con transfer_requested=True → fallback outcome.outcome == "transferred"
    # call sin turnos → summary == "No conversation content was recorded."
    # FakeLLM que lanza LLMError → igualmente devuelve fallback y persiste
```
`tests/test_relay.py` (usa `TestClient(app).websocket_connect`; la app se crea con `create_app(settings, http_transport=MockTransport(200))`; la call se crea en BD a través de `app.state.sessionmaker` antes de conectar):
```python
def test_setup_sends_greeting_and_prompt_returns_reply(...):
    # send {"type":"setup","callSid":"CA1"} → receive == {"type":"text","token":GREETING,"last":True}
    # FakeLLM([LLMReply("Of course. What is your name?", [])])
    # send {"type":"prompt","voicePrompt":"I need help for my mother","last":True} → receive {"type":"text","token":"Of course. What is your name?","last":True}
    # en BD: turnos [caller, assistant]

def test_interrupt_cancels_in_flight_reply(...):
    # FakeLLM([LLMReply("This should never be sent", [])], delay=0.6)
    # send prompt; sleep 0.15 (server ya inició la generación); send {"type":"interrupt"}
    # send {"type":"end"}; close
    # en BD: turnos caller y system "caller interrupted"; NO existe turno assistant

def test_end_finalizes_call_and_delivers_webhook(...):
    # FakeLLM([LLMReply("Bye", []), LLMReply("{...outcome JSON...}", [])])
    # setup; prompt "hi" → reply; send {"type":"end"}
    # (esperar a que termine el handler: reintentar lectura de BD hasta 2 s)
    # call.status == "completed", call.outcome_json is not None, list_deliveries(call.id) == 1 con status "sent"
    # turnos incluyen assistant con la respuesta

def test_llm_error_sends_fallback_and_ws_stays_up(...):
    # FakeLLM que lanza LLMError → recibe {"type":"text","token":"Sorry, I had trouble with that. Could you say it again?","last":True}
    # luego un segundo prompt con FakeLLM que ahora devuelve texto... (o basta verificar que el WS sigue abierto y acepta dtmf sin caerse)
```
`tests/test_twilio_webhooks.py` (añadir): `test_status_completed_triggers_finalize_once` — crea la call por `/voice` + un turno, POST `/status` `{"CallSid":…, "CallStatus":"completed"}` dos veces (firmado, con app de `create_app(settings, http_transport)` y `client_webhook_url` configurado) → 204; `call.outcome_json is not None`; `len(list_deliveries(call.id)) == 1`.

- [ ] **Step 2: Correr y ver fallar**: `uv run pytest tests/test_webhooks.py tests/test_postcall.py tests/test_relay.py -q`

- [ ] **Step 3: Implementar**

- `webhooks.py` (`WebhookDispatcher`): `deliver_call_completed(call, payload)`: si no `settings.client_webhook_url` → `None`; `key = f"call.completed:{call.id}"`; `existing = await repo.get_delivery_by_key(key)`; si `existing and existing.status == "sent"` → `existing`; si no existe → `repo.create_delivery(call.id, "call.completed", url, payload, key)`; `body = json.dumps(payload, separators=(",", ":")).encode()`; bucle `for attempt in range(MAX_WEBHOOK_ATTEMPTS)`: `attempts += 1`; `try: resp = await self.http.post(url, content=body, headers={...})`; 2xx → `update_delivery(id, status="sent", attempts=attempts, last_status_code=resp.status_code, last_error=None, delivered_at=utcnow())` y devolver; 4xx≠429 → `failed` (con `last_status_code`, `last_error=f"HTTP {resp.status_code}"`) y devolver; 5xx/429 → guardar `last_status_code`/`last_error`; si no es el último intento → `await self.sleep(0.5 * 2**attempt)`; al agotar → `failed`. Excepción `httpx.HTTPError` → `last_error=str(e)`, `last_status_code=None`, mismo backoff; al final `failed`. `deliver_alert`: análogo sin reintentos, body `{"event":"alert.created","alert_id":alert.id,"call_id":alert.call_id,"kind":alert.kind,"message":alert.message}`; headers `X-VoicePilot-Event: alert.created`, `X-VoicePilot-Delivery: alert-{alert.id}`, firma con `sign_payload`; 2xx → `repo.set_alert_status(alert.id, "sent", utcnow())` → True; fallo o sin URL → (si hay URL, `set_alert_status("failed")`) → False.
- `postcall.py`: `CallOutcome` con literales del spec §10 (`ConfigDict(extra="forbid")`); `SUMMARY_SYSTEM` = "You summarize a home-care intake phone call. Return ONLY a JSON object with exactly these keys: intent (one of new_lead, existing_client, follow_up, general_question, complaint, other), summary (string, 2 sentences max), outcome (one of qualified, callback_requested, transferred, information_only, not_qualified, voicemail, unknown), urgency (high, medium, low, none), needs_followup (boolean), key_points (array of strings), red_flags (array of strings)."; `parse_outcome(text)`: recorta desde el primer `{` hasta el último `}` e intenta `CallOutcome.model_validate_json`; `None` si falla; `fallback_outcome(turns, call)`: como spec §10; `finalize_call(call_id, repo, llm, dispatcher)`: idempotente; sin turnos → fallback con summary `"No conversation content was recorded."`; con turnos → transcript `"\n".join(f"{t.role}: {t.text}" for t in turns)` como mensaje user; `reply = await llm.complete(SUMMARY_SYSTEM, [{"role":"user","content":transcript}], [])` dentro de try/except (cualquier excepción → fallback); `outcome = parse_outcome(reply.text or "") or fallback_outcome(turns, call)`; `call = await repo.set_outcome(call_id, outcome.summary, outcome.model_dump())`; `await dispatcher.deliver_call_completed(call, {"event":"call.completed","call_id":call.id,"from_number":call.from_number,"summary":call.summary,"outcome":call.outcome_json})`; devuelve `outcome`. `deliver_call_completed` acepta el payload dict ya armado.
- `relay.py`: `router = APIRouter()`; handler WS:
  - `await websocket.accept()`; `app = websocket.app`; `settings = app.state.settings`; abrir sesión (`async with app.state.sessionmaker() as session: repo = Repo(session)`), `call = await repo.get_call(call_id)`; si no existe → `await websocket.close(code=1008)` y return.
  - `form = load_form(SAMPLE_FORM_PATH)` (si falla → `None`); `ctx = ToolContext(call_id, repo, settings, caller_phone=call.from_number, followup_service=app.state.followup_service, form=form, alert_sink=app.state.dispatcher.deliver_alert)`; `session_agent = AgentSession(call, repo, app.state.llm, settings, ctx, form=form)`.
  - Estado: `current_task: asyncio.Task[str] | None = None`; helper `async def send_text(text)`: `await websocket.send_json({"type":"text","token":text,"last":True})`.
  - `while True: try: msg = await websocket.receive_json() except WebSocketDisconnect: break`; `mtype = msg.get("type")`: `"setup"` → `await send_text(GREETING)`; `"prompt"` → `text = str(msg.get("voicePrompt","")).strip()`; si vacío → continue; `await repo.add_turn(call.id, "caller", text)`; iniciar tarea `async def _run()`: `try: reply = await session_agent.respond(text) except asyncio.CancelledError: raise except Exception as e: log.warning("agent error: %s", type(e).__name__); reply = AGENT_ERROR_TEXT; await repo.add_turn(call.id, "assistant", reply); await send_text(reply)`; `current_task = asyncio.create_task(_run())` (si había una tarea anterior terminada, limpiar). Para no filtrar texto obsoleto: `_run` solo envía si no fue cancelada (al cancelar, `CancelledError` se relanza y el `send_text` posterior no se ejecuta). `"interrupt"` → si `current_task and not current_task.done()`: `current_task.cancel()`; `with suppress(asyncio.CancelledError): await current_task`; `current_task = None`; `await repo.add_turn(call.id, "system", "caller interrupted")`; `"dtmf"` → `await repo.add_turn(call.id, "system", f"dtmf: {msg.get('digit','')}")`; `"end"` → break; otro → ignorar.
  - `AGENT_ERROR_TEXT = "Sorry, I had trouble with that. Could you say it again?"` (constante en relay.py).
  - Al salir (end o desconexión): si `current_task and not current_task.done()`: cancelar y esperar; `call = await repo.get_call(call.id)`; si `call.status not in ("transferred",)`: `await repo.update_call_status(call.id, "completed", ended_at=call.ended_at or utcnow())`; luego `with suppress(Exception): await finalize_call(call.id, repo, app.state.llm, app.state.dispatcher)`. Cerrar el WS con `with suppress(Exception): await websocket.close()`.
  - Nota: la sesión SQLAlchemy debe hacer commit en cada método del repo (ya lo hace), así que la misma `session` puede vivir todo el WS.
- `main.py`: en el lifespan crear `http = httpx.AsyncClient(transport=http_transport)`; `app.state.http = http`; `app.state.llm = build_llm(settings, http)`; `app.state.twilio_client = TwilioRestClient(settings.twilio_account_sid, settings.twilio_auth_token) if settings.twilio_account_sid and settings.twilio_auth_token else FakeTwilioClient()`; `app.state.dispatcher = WebhookDispatcher(app.state.sessionmaker…, settings, http)` (el dispatcher recibe `sessionmaker` o un callable `repo_factory`; definición: `WebhookDispatcher(repo_factory: Callable[[], AbstractAsyncContextManager[Repo]], settings, http, sleep=asyncio.sleep)` — para los tests de webhooks se admite también pasar un `Repo` directo mediante `WebhookDispatcher.for_repo(repo, settings, http, sleep)`; documentar ambas). Implementación sugerida: el constructor acepta `repo_or_factory`; si tiene `deliver_call_completed` no… Simplificar: `WebhookDispatcher(repo_factory, settings, http, sleep=asyncio.sleep)` donde `repo_factory` es `async def () -> AsyncIterator[Repo]`-like: usar un helper `async with self._repo() as repo:`; y `@classmethod def from_repo(cls, repo, settings, http, sleep=asyncio.sleep)` que envuelve un repo fijo. En `main`: `repo_factory = lambda: _session_scope(app.state.sessionmaker)` con `@asynccontextmanager async def _session_scope(maker): async with maker() as s: yield Repo(s)`. `app.state.followup_service = FollowupService(repo_factory-using…, settings, app.state.twilio_client)` — misma idea: `FollowupService` también necesita repos; en los tests de Task 4 se pasó un `Repo` directo. Para unificar: `FollowupService(repo, settings, twilio_client)` acepta un `Repo` (Task 4) y `main` crea uno por request? No: los servicios guardan estado de sesión. Solución: en `main.py` los endpoints abren su propia sesión y crean `Repo`; para `app.state.followup_service` y `app.state.dispatcher` usar las variantes con `sessionmaker`: `FollowupService.with_sessionmaker(maker, settings, twilio_client)` y `WebhookDispatcher.with_sessionmaker(maker, settings, http, sleep=…)` que abren `async with maker() as s: repo = Repo(s)` en cada operación. Implementar `FollowupService` de forma que acepte `repo: Repo | None` o `sessionmaker`; más simple: **Task 4 implementa `FollowupService(repo, settings, twilio_client)` y Task 6 añade `classmethod with_sessionmaker(cls, sessionmaker, settings, twilio_client)`** que crea una instancia con `repo=None` y sobrescribe un helper `async _repo()` (context manager: si `self._repo_fixed` → yield; si no → `async with self._sessionmaker() as s: yield Repo(s)`). Igual para `WebhookDispatcher`. `main` usa `with_sessionmaker`.
  - `/status`: tras actualizar estado, si `mapped in {"completed", "failed"}` y `call.outcome_json is None` → `await finalize_call(call.id, repo, request.app.state.llm, request.app.state.dispatcher)`.
  - `app.include_router(relay.router)`.

- [ ] **Step 4: Correr tests y checks**: `uv run pytest -q && uv run ruff check . && uv run ruff format --check . && uv run pyright`

- [ ] **Step 5: Commit**

```bash
git add voicepilot/webhooks.py voicepilot/postcall.py voicepilot/relay.py voicepilot/main.py voicepilot/followups.py voicepilot/webhooks.py tests/test_webhooks.py tests/test_postcall.py tests/test_relay.py tests/test_twilio_webhooks.py
git commit -m "feat: conversationrelay websocket, post-call outcome and signed webhooks"
```

---

### Task 7: API admin, dashboard, simulador CLI, README y despliegue

**Files:**
- Create: `voicepilot/api.py`, `voicepilot/dashboard.py`, `voicepilot/templates/dashboard.html`, `voicepilot/simulate.py`, `render.yaml`, `tests/test_api.py`, `tests/test_simulate.py`, `tests/test_dashboard.py`
- Modify: `voicepilot/main.py` (incluir routers `api.router` y `dashboard.router`), `README.md` (contenido final)

**Interfaces:**
- Consumes: `create_app`, `Repo`, `Settings` y todo lo anterior.
- Produces: `api.router` (`prefix="/api"`, `dependencies=[Depends(require_api_key)]`) con `GET /calls`, `GET /calls/{call_id}`, `GET /leads`, `GET /alerts`; `api.mask_phone(phone: str) -> str` (`"***" + phone[-4:]`, `"***"` si `len(phone) < 4`); `dashboard.router` con `GET /` (HTML); `simulate.SCENARIOS` (`qualify|form|followup|transfer|callback|voicemail`), `simulate.run_scenario(scenario: str, db_url: str | None = None) -> dict`, `simulate.main(argv: list[str] | None = None) -> int`.

- [ ] **Step 1: Tests (fallan primero)**

`tests/test_api.py`: sin header → 401 `{"detail":"invalid api key"}`; con `X-API-Key: dev-admin-key` → 200; `GET /api/calls` devuelve la call con `from_number` enmascarado (`"***0001"`), `outcome` y `summary`; `GET /api/calls/{id}` trae `transcript`, `lead`, `form_answers`, `followups`, `alerts`; id inexistente → 404; `/api/leads` y `/api/alerts` → 200 listas; `mask_phone("+15551230001") == "***0001"`, `mask_phone("12") == "***"`.
`tests/test_dashboard.py`: `GET /` → 200, `text/html`, contiene `"VoicePilot"`, la llamada enmascarada (`"***0001"`) y **no** contiene el número completo `"+15551230001"`.
`tests/test_simulate.py`: `simulate.main(["--scenario", "qualify", "--db", f"sqlite+aiosqlite:///{tmp_path/'sim.db'}"]) == 0`; stdout contiene `"Caller:"`, `"Maya:"`, `"Outcome:"`, `"qualified"`; para cada escenario de `SCENARIOS`, `await run_scenario(name, db_url)` devuelve dict con claves `call_id`, `outcome`, `transcript` y `outcome["outcome"]` en el conjunto esperado (`qualify→qualified`, `form→callback_requested` o `qualified` según script, `followup→callback_requested`, `transfer→transferred`, `callback→callback_requested`, `voicemail→voicemail`/`unknown`).
- [ ] **Step 2: Correr y ver fallar**: `uv run pytest tests/test_api.py tests/test_dashboard.py tests/test_simulate.py -q`

- [ ] **Step 3: Implementar**

- `api.py`: serialización `call_to_dict(call)` → `{"id","direction","from_number": mask_phone(...),"to_number": mask_phone(...),"status","started_at": iso, "ended_at": iso|None, "summary","outcome": call.outcome_json}`; `GET /api/calls` usa `repo.list_calls(limit)`; `GET /api/calls/{call_id}` → 404 `{"detail":"call not found"}` si no existe; incluye `transcript` (`role,text,interrupted,created_at`), `lead` (dict o None), `form_answers` (agrupado por `form_id` → dict? usar `{form_id: {field: answer}}`; incluir todos los form_id presentes en las respuestas), `followups`, `alerts` (teléfonos enmascarados en followups). `GET /api/leads` → lista con teléfono enmascarado. `GET /api/alerts` → lista.
- `dashboard.py`: `templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))`; `GET /` renderiza `dashboard.html` con `calls` (máximo 50, cada una con `id`, `direction`, `from_masked`, `status`, `started_at`, `outcome_label` = `outcome_json.get("outcome")` o `"—"`, `summary`). `dashboard.html`: HTML5 mínimo, `<title>VoicePilot</title>`, `<h1>VoicePilot — calls</h1>`, tabla con estilos inline; sin JS.
- `simulate.py`: `SCENARIOS: dict[str, dict]` con guiones `{ "utterances": [...], "replies": [LLMReply(...)], "expected_outcome": "..." }`; `run_scenario` crea engine SQLite en `db_url or "sqlite+aiosqlite:///./simulate.db"` (temporal si None? usar `sqlite+aiosqlite:///:memory:` no sirve con async entre conexiones → usar archivo en `tempfile.mkdtemp()` cuando `db_url is None`), `init_db`, `Repo`, `Settings(_env_file=None, database_url=..., llm_use_fake=True, client_webhook_url="https://crm.example/hook", alerts_webhook_url="https://alerts.example/hook", public_base_url="https://voicepilot.example")`, `FakeLLM(script)`, `FakeTwilioClient`, `FollowupService`, `WebhookDispatcher` con `httpx.AsyncClient(transport=MockTransport(handler que devuelve 200 y registra))`, crea call, `AgentSession` con `load_form(SAMPLE_FORM_PATH)`, itera utterances → `reply = await session.respond(u)`; añade turnos al repo; imprimir `Caller: u` y `Maya: reply`; luego `outcome = await finalize_call(call.id, repo, llm?, dispatcher)` — ojo: el FakeLLM del guion ya se consumió; usar un segundo `FakeLLM([LLMReply(json.dumps(expected_outcome_dict), [])])` como `summary_llm`; imprime `Lead: {json}`, `Outcome: {json}`, `Webhook: call.completed -> 200 (signed)`; devuelve `{"call_id","outcome","transcript","lead"}`; cierra `http` y `engine.dispose()`. `main(argv)`: `argparse` con `--scenario` (choices, default `qualify`) y `--db` opcional; `asyncio.run(run_scenario(...))`; `return 0`; `if __name__ == "__main__": raise SystemExit(main())`.
- `render.yaml`: blueprint Render con `databases: [{name: voicepilot-db, plan: free, databaseName: voicepilot, user: voicepilot}]` y `services: [{type: web, name: voicepilot, runtime: docker, plan: free, healthCheckPath: /health, envVars: [{key: DATABASE_URL, fromDatabase: {name: voicepilot-db, property: connectionString}}, {key: LLM_USE_FAKE, value: "true"}, …]}` (los secretos con `sync: false`).
- `README.md` final, en inglés: qué es, diagrama ASCII de arquitectura, recomendación técnica (ConversationRelay vs ElevenLabs Agents vs OpenAI Realtime, con por qué), quickstart (`uv sync`, `uv run python -m voicepilot.simulate --scenario qualify`, `uv run uvicorn voicepilot.main:app --port 8185`, `docker compose up --build`), variables de entorno (tabla), endpoints (tabla spec §5), tools (tabla spec §7), reglas TCPA/DNC y privacidad, despliegue en Render (blueprint) / Fly / Docker, guion de demo y de video (2–3 min), límites conocidos (spec §14).
- `main.py`: `app.include_router(api.router)` y `app.include_router(dashboard.router)`.

- [ ] **Step 4: Correr todo**: `uv run pytest -q && uv run ruff check . && uv run ruff format --check . && uv run pyright`
- [ ] **Step 5: Commit**

```bash
git add voicepilot/api.py voicepilot/dashboard.py voicepilot/templates/dashboard.html voicepilot/simulate.py voicepilot/main.py render.yaml README.md tests/test_api.py tests/test_dashboard.py tests/test_simulate.py
git commit -m "feat: admin api, dashboard, cli simulator and deployment docs"
```
