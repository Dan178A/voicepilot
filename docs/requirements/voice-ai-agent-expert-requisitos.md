# Requisitos — "Voice AI Agent Expert" (Upwork)

**Fuente:** posting de Upwork `2137615251786895054` — https://www.upwork.com/jobs/~022137615251786895054
**Publicado:** 28-dic-2026 · **Consultado:** 28-dic-2026 (~21:45 hora VE)
**Archivo relacionado:** spec del proyecto demo en `docs/specs/2026-12-28-voicepilot-mvp-design.md` · plan en `docs/superpowers/plans/2026-12-28-voicepilot-mvp.md`

---

## 1. El cliente

- **Negocio:** empresa de *home care* de EE. UU. (estado MA): ayuda a familias a cobrar por cuidar de un familiar en casa. Su equipo pasa mucho tiempo al teléfono y quiere agentes de voz de IA que atiendan gran parte de esas llamadas.
- **Historial en Upwork:** 4.99★ (91 reseñas), 157 contratos, 84 trabajos con contratación, **89 % hire rate**, **$229.912 gastados**, 5.795 h, 35 contratos activos, 6 jobs abiertos.
- **Antecedente directo:** contrató un "ElevenLabs Conversational Agent" en marzo 2026 (5★) → ya conoce el terreno de agentes de voz y contrata de verdad.
- **Señal de proceso:** al 28-dic el posting está fresco: 0 invitaciones enviadas, 0 a entrevista, 0 contratados.

## 2. Términos del posting

| Campo | Valor |
|---|---|
| Tarifa | **$20–45/h** (rango definido por el cliente) |
| Dedicación | **Full-time — 30+ h/semana** |
| Duración | **3 a 6 meses** |
| Nivel | Expert |
| Contrataciones | 1 |
| Costo de postular | **13 Connects** (saldo de Daniel: 26) |
| Competencias | **50+ propuestas** al momento de la consulta |
| Categoría | Web, Mobile & Software Dev → AI Apps & Integration |
| Preferencias del cliente | Todos los freelancers · inglés: cualquiera · sin mínimo de ganancias ni JSS |

## 3. Qué quieren construir (casos de uso textuales del posting)

- Un agente de voz que **califica leads**, responde preguntas y **dispara el siguiente paso después de la llamada usando webhooks**.
- Un agente de voz que **guía a la persona por un formulario o PDF en lenguaje sencillo**.
- Un agente de voz que hace **llamadas de seguimiento** y **avisa al equipo cuando alguien necesita ayuda**.

## 4. Cómo será la colaboración

- El cliente entrega recursos para entender qué debe hacer el agente; el freelancer **diseña, construye y prueba el agente**; cuando está listo se prueba juntos.
- El cliente **conecta el agente a su aplicación** (nosotros exponemos APIs/webhooks).
- El freelancer **mejora el agente después del lanzamiento con base en llamadas reales**.

## 5. Requisitos de cada agente

- Sonar natural y paciente.
- Manejar **interrupciones**, **buzón de voz (voicemail)**, **callbacks** y preguntas inesperadas.
- **Pasar la llamada o una pregunta a una persona del equipo** cuando hace falta.
- Usar **información de contexto durante la llamada**.
- **Devolver respuestas, transcripción y resultado (outcome)** al cliente después de la llamada.

## 6. Requisitos del candidato ("You are a good fit if you…")

1. Has **desplegado agentes de voz que atendieron llamadas reales**, no solo demos.
2. Puedes escuchar cómo atiende llamadas el equipo del cliente y convertirlo en un agente que lo hace bien.
3. Sabes **mover datos dentro y fuera de un agente de voz usando webhooks y APIs**.
4. Has **conectado agentes de voz a Twilio** (es la plataforma de telefonía del cliente).
5. Puedes tomar un proyecto y avanzar con él, y hacer buenas preguntas cuando algo no está claro.
6. Eres experto de la materia y haces **recomendaciones fundadas sobre la mejor forma de lograrlo**.
7. **Elige la plataforma de voice AI que considere mejor** y, si recomienda un modelo o herramienta, **explica por qué es la correcta para el cliente**.

## 7. Deseables ("Nice to have")

- Experiencia con **ElevenLabs u OpenAI**.
- **Fondo en desarrollo de software**.
- Experiencia en **salud / healthcare o con HIPAA**.
- Conocimiento de **normas de EE. UU. sobre llamadas con IA y consentimiento (TCPA)**.

## 8. Brechas de Daniel y cómo cubrirlas en la propuesta

| Requisito | Estado de Daniel | Cómo cubrirlo |
|---|---|---|
| Agentes de voz atendiendo llamadas reales | Tiene `RealtimeVoiceAssistant` (Rust/Tokio + Python + Gemini Live, streaming STT/TTS, sub-100 ms) pero **no es telefonía en producción** | Ser honesto: vender la ingeniería de voz en tiempo real (WebSocket, barge-in, latencia) y **mostrar un proyecto desplegado con Twilio** (este repo) + ofrecer la prueba real con el número del cliente |
| Escuchar llamadas reales y convertirlas en agente | No lo ha hecho explícitamente | Describir el flujo: escuchar → playbook → prompts/herramientas → evaluación con transcripciones (proponer un loop de mejora) |
| Webhooks y APIs dentro y fuera del agente | **Sí** — automatizaciones con webhooks, OAuth 2.0, colas en PostgreSQL, workers (Mercado Libre), FastAPI/Pydantic | Usar ejemplos concretos: webhook firmado idempotente, reintentos, resultado estructurado de la llamada |
| Twilio | Sin integración directa | El demo incluye webhooks Twilio reales (firma, TwiML, ConversationRelay WS, status callback, `<Dial>` a humano) y las llamadas salientes (API REST) |
| Recomendación técnica fundada | Puede hacerla | **Recomendación:** Twilio **ConversationRelay** (ASR/TTS los maneja Twilio, voz de ElevenLabs; el cerebro y las herramientas viven en nuestro WebSocket). Alternativas a citar: ElevenLabs Agents y OpenAI Realtime si el cliente prefiere plataforma gestionada |
| ElevenLabs / OpenAI | Gemini Live + Ollama local | Decir que la capa de LLM es un adaptador compatible con OpenAI (y que ElevenLabs Agents es la otra ruta recomendable) |
| Healthcare / HIPAA | No | Diseño "HIPAA-aware": minimizar PHI en logs, DNC/opt-out, aviso de grabación, y decir que una firma BAA es el paso siguiente si hay PHI |
| TCPA | Aprendizaje previo | Ventana de llamadas 8:00–21:00 hora local del destinatario, lista DNC/opt-out, máximo de intentos |

## 9. Trazabilidad requisito → proyecto demo (`VoicePilot`)

| Requisito del posting | Funcionalidad de VoicePilot | Tarea del plan |
|---|---|---|
| Twilio (webhooks, TwiML, firma, transferencia) | `/webhooks/twilio/voice`, `/connect/{call_id}`, `/status`; validación de firma Twilio; `<Connect><ConversationRelay>` | T3 |
| Agente conversacional con interrupciones | `WS /ws/relay/{call_id}`: `setup`, `prompt`, `interrupt` (cancela la respuesta en curso), `dtmf`, `end` | T6 |
| Calificar leads | tool `qualify_lead` (puntuación y campos faltantes) | T5 |
| Guiar por formulario o PDF | `forms.py`: cuestionario desde JSON o PDF; tool `record_form_answer` con progreso y siguiente pregunta | T4, T5 |
| Disparar el siguiente paso tras la llamada (webhooks) | `postcall.py` (resumen + `CallOutcome` estructurado) → `webhooks.py` (POST firmado, reintentos, idempotencia) | T6 |
| Llamadas de seguimiento | tool `schedule_followup` + `followups.py` (ventana TCPA 8–21, DNC, `next_calling_window`, API REST de Twilio) | T4, T5 |
| Avisar al equipo cuando alguien necesita ayuda | tool `alert_team` → registro + webhook de alertas | T5, T6 |
| Pasar la llamada a una persona | tool `transfer_to_human` → `<Dial>` al número humano en `/connect/{call_id}` | T3, T5 |
| Usar contexto durante la llamada | tool `lookup_caller` (último lead por teléfono) + contexto del formulario en el system prompt | T5 |
| Devolver transcripción y resultado | Tablas `turns` y `calls.outcome_json`; API admin y dashboard | T2, T7 |
| Buzón de voz / callbacks | Escenario `voicemail` y `callback` en el simulador; callback vía `schedule_followup` | T5, T7 |
| Recomendación de plataforma | `docs/specs/…` §Decisiones y README | T7 |
