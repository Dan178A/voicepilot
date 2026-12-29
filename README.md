<div align="center">

# VoicePilot

**An AI voice-intake agent for a home-care agency — production-shaped, offline-testable, deployable.**

[![CI](https://github.com/Dan178A/voicepilot/actions/workflows/ci.yml/badge.svg)](https://github.com/Dan178A/voicepilot/actions/workflows/ci.yml)
![Python](https://img.shields.io/badge/Python-3.11%2B-3776AB?logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-async-009688?logo=fastapi&logoColor=white)
![Twilio](https://img.shields.io/badge/Twilio-ConversationRelay-F22F46?logo=twilio&logoColor=white)
![PostgreSQL](https://img.shields.io/badge/PostgreSQL-17-4169E1?logo=postgresql&logoColor=white)
![Lint](https://img.shields.io/badge/Ruff%20%2B%20Pyright-clean-4B8BBE)

*A demo GIF of one call: ring → Maya qualifies the caller → structured outcome → signed webhook.*

<img src="assets/demo.gif" alt="VoicePilot demo — an AI agent answers a call, qualifies the lead, fills the intake form, and delivers a signed webhook" width="820">

</div>

---

## What it does

Built on **Twilio ConversationRelay** with a FastAPI + SQLAlchemy (async) backend, VoicePilot answers inbound calls (and places outbound follow-ups) as **"Maya"** — then hands a structured result back to the client's system:

| | Capability | In one line |
|---|---|---|
| 🎙️ | **Voice intake** | Answers every call with Maya (ASR/TTS/barge-in handled by Twilio, business logic stays in Python). |
| 🏷️ | **Lead qualification** | Collects name, phone, care needs, location, urgency and consent; scores 0–100 and reports what's missing. |
| 📋 | **Guided intake form** | Asks one question at a time from a JSON or PDF form; saves each answer and tracks progress (`3/7`). |
| ⏰ | **TCPA-compliant callbacks** | Schedules outbound calls only inside **8:00–21:00 in the recipient's local time** and honors the DNC/opt-out list. |
| 🚨 | **Urgent help & transfer** | Fires an alert webhook and transfers the live call to a human via Twilio `<Dial>`. |
| 📦 | **Post-call delivery** | Produces a structured `CallOutcome` + summary + transcript and POSTs it **HMAC-SHA256-signed**, with retries and idempotency. |
| 🔎 | **Visibility** | Admin API (`X-API-Key`) + public HTML dashboard; phones always masked (`***1234`); **no audio is stored**. |
| 🧪 | **Runs with zero credentials** | `FakeLLM`, `FakeTwilioClient` and mocked webhooks: a complete call, offline, with no API keys. |

## How a call flows

```mermaid
sequenceDiagram
    autonumber
    participant P as 📱 Caller
    participant T as Twilio Voice
    participant V as VoicePilot (FastAPI)
    participant L as LLM (OpenAI-compatible)
    participant H as 👤 Human (transfer)
    participant C as Client CRM

    P->>T: dials the agency number
    T->>V: POST /webhooks/twilio/voice (validated X-Twilio-Signature)
    V-->>T: TwiML: Connect → ConversationRelay (wss://…/ws/relay/{call_id})
    T->>V: WSS: setup · prompt · interrupt · dtmf · end
    V->>L: tool-calling loop (max 4 rounds)
    Note over L,V: tools: qualify_lead · record_form_answer ·<br/>schedule_followup · alert_team · transfer_to_human · lookup_caller
    V-->>T: {"type":"text","token":…,"last":true} → Twilio speaks it
    opt caller needs a person / risk detected
        V-->>H: POST /webhooks/twilio/connect/{id} → <Dial> human
    end
    Note over V: finalize_call — atomic claim, runs exactly once
    V->>C: POST call.completed<br/>X-VoicePilot-Signature: HMAC-SHA256 · idempotent · 3 retries
```

## Architecture

```mermaid
flowchart LR
    subgraph voice ["Voice layer"]
        TW["Twilio Voice<br/>ASR · TTS · barge-in"] <-->|"ConversationRelay WSS"| RL["relay.py<br/>AgentSession"]
    end
    subgraph brain ["Agent"]
        RL --> TO["tools.py<br/>6 tools"]
        TO -->|"OpenAI-compatible adapter"| LLM["LLM<br/>any provider / FakeLLM"]
    end
    subgraph biz ["Business logic"]
        FU["followups.py<br/>TCPA window · DNC<br/>outbound calls"]
        PC["postcall.py<br/>CallOutcome (LLM→JSON, fallback)"]
        WH["webhooks.py<br/>signed · retried · idempotent"]
    end
    subgraph surface ["Data + API"]
        DB[("SQLAlchemy async<br/>SQLite ⇄ PostgreSQL 17")]
        API["Admin API<br/>X-API-Key"]
        DASH["Dashboard GET /<br/>masked phones"]
    end
    RL --> FU
    RL --> PC
    PC --> WH
    RL --> DB
    FU --> DB
    WH -->|"call.completed"| C["🧾 Client CRM"]
    WH -.->|"alert.created"| A["🚨 Team channel"]
    API --> DB
    DASH --> DB
```

**Why ConversationRelay?** Twilio owns the phone, the speech recognition, the voices (`RELAY_VOICE`) and barge-in; this server only exchanges JSON text. The whole business layer — tools, lead scoring, TCPA window, opt-outs, persistence, webhooks — is pure Python and fully testable without telephony (`tests/`). The LLM is an adapter (`LLM_BASE_URL` + `LLM_MODEL`): swap in any OpenAI-compatible provider. ElevenLabs Agents is the right pick when fastest-launch-on-a-managed-platform outweighs custom orchestration; OpenAI Realtime when raw audio control outweighs the moving parts. For a phone-first intake workflow where TCPA correctness matters more than milliseconds of prosody, ConversationRelay is the pragmatic choice — details in the [design spec](docs/specs/2026-12-28-voicepilot-mvp-design.md).

## 🚀 Quickstart

Requirements: Python 3.11+ and [uv](https://docs.astral.sh/uv/).

```bash
uv sync                                          # install
uv run python -m voicepilot.simulate --scenario qualify   # full call replay, zero credentials
uv run uvicorn voicepilot.main:app --port 8185   # dashboard → http://localhost:8185/
```

With PostgreSQL 17:

```bash
docker compose up --build    # app on :8000 · postgres on :5433
```

### Offline simulator

Replays scripted calls through the **real** `AgentSession`, tools, `finalize_call` and `WebhookDispatcher` (fakes included) — it prints the conversation, lead, outcome and the signed webhook deliveries:

```bash
uv run python -m voicepilot.simulate --scenario transfer              # urgent fall-risk → alert + handoff
uv run python -m voicepilot.simulate --scenario qualify \
  --db sqlite+aiosqlite:///./voicepilot.db                            # keep the call → see it in the dashboard
```

| Scenario | Shows | Outcome |
|---|---|---|
| `qualify` | lead qualification + scoring | ✅ `qualified` |
| `form` | 7-field intake form + callback scheduling | ✅ `callback_requested` |
| `followup` | busy caller asks for a callback (TCPA-scheduled) | ✅ `callback_requested` |
| `transfer` | urgent fall risk → alert + transfer to human | 🔁 `transferred` |
| `callback` | services/pricing question, callback tomorrow | ✅ `callback_requested` |
| `voicemail` | call reaches an answering machine | 📼 `voicemail` |

## 🧠 Agent tools

One system prompt (persona "Maya"), one tool loop (max 4 rounds), six tools with OpenAI function-calling schemas:

| Tool | Effect | Returns |
|---|---|---|
| `lookup_caller` | normalizes phone to E.164, finds a known lead | found / not found |
| `qualify_lead` | upserts the lead, computes `lead_score()` (name+phone+care_needs 20 each, state+zip 15, urgency 10) | `qualified`, `score`, `missing_fields` |
| `record_form_answer` | validates against the loaded form and saves | `progress: "3/7"`, `next_question` |
| `schedule_followup` | opt-out check + TCPA window recompute, stores callback | `due_at` or `opted_out` |
| `alert_team` | creates an `urgent_help` alert (webhook if configured) | `alert_id`, `sent` |
| `transfer_to_human` | marks the call for `<Dial>` handoff with a reason | `transfer: requested` |

## 🔌 HTTP & WebSocket surface

| Endpoint | Auth | What it does |
|---|---|---|
| `GET /health` | public | service + database + LLM mode health |
| `GET /` | public | minimal HTML dashboard (masked phones) |
| `POST /webhooks/twilio/voice` | Twilio signature | validates signature, creates the call, returns `ConversationRelay` TwiML |
| `WS /ws/relay/{call_id}` | Twilio | ConversationRelay protocol: greeting, replies, interruption cancel, finalization |
| `POST /webhooks/twilio/connect/{id}` | Twilio signature | `<Dial>` human if transferred, else `<Hangup/>` (idempotent) |
| `POST /webhooks/twilio/status` | Twilio signature | monotonic status updates; triggers finalization when the call ends |
| `GET /api/calls[/{id}]` · `/api/leads` · `/api/alerts` | `X-API-Key` | admin API, phones masked, `401` on bad key |

**Outbound webhook (`call.completed`):** body is `{"event","call_id","from_number","summary","outcome"}` with headers `X-VoicePilot-Event`, `X-VoicePilot-Delivery` and `X-VoicePilot-Signature = hex(HMAC-SHA256(body, WEBHOOK_SIGNING_SECRET))`. Delivery is idempotent (`call.completed:{call_id}`), retried up to **3** attempts with backoff on network errors / 5xx / 429, and other 4xx fail without retry. Verify signature client-side:

```python
from voicepilot.security import verify_signature
verify_signature(secret, body, signature)  # True only for the exact bytes posted
```

The `CallOutcome` pydantic model: `intent` · `summary` · `outcome` (`qualified` | `callback_requested` | `transferred` | `information_only` | `not_qualified` | `voicemail` | `unknown`) · `urgency` · `needs_followup` · `key_points` · `red_flags` — strict JSON from the LLM with a deterministic fallback when parsing fails.

## 🛡️ Compliance & privacy posture

- **Calling window** — outbound follow-ups dial only **8:00–21:00** in the recipient's timezone; a due call outside the window is deferred to the next 8:00 local (DST-crossing tested).
- **DNC / opt-out** — `opt_outs` are never scheduled and queued follow-ups are skipped at dial time; phones normalize to E.164 at every boundary so `(305) 555-0123` ≡ `3055550123` ≡ `+13055550123`.
- **Masked phones** — `***1234` in the API, dashboard and CLI; full numbers exist only where dialing/lookups need them.
- **No audio stored** — text turns only; Twilio handles call audio. The greeting discloses the AI assistant.
- **Signed & idempotent delivery** — inbound Twilio webhooks fail closed on a bad/missing `X-Twilio-Signature`; outbound webhooks are HMAC-SHA256-signed, idempotent and retried.
- **HIPAA-aware, not HIPAA-compliant** — no audio, masked phones, no phone numbers in logs; a BAA + client-managed encryption is the next step for real PHI.

## ⚙️ Configuration

Copy `.env.example` → `.env`. Flat names, no prefix:

| Variable | Default | Purpose |
|---|---|---|
| `DATABASE_URL` | `sqlite+aiosqlite:///./voicepilot.db` | use `postgresql+asyncpg://…` in production (`postgres://` auto-normalizes) |
| `PUBLIC_BASE_URL` | `http://localhost:8000` | signs/validates Twilio webhooks, builds `wss://` relay URL |
| `TWILIO_ACCOUNT_SID` / `TWILIO_AUTH_TOKEN` | empty | enables real outbound calls + signature validation |
| `TWILIO_FROM_NUMBER` | `+15550100000` | sender number for follow-up calls (E.164) |
| `TWILIO_VALIDATE_SIGNATURE` | `true` | keep `true` in production |
| `HUMAN_TRANSFER_NUMBER` | `+15550100001` | `<Dial>` target on transfer |
| `ADMIN_API_KEY` | `dev-admin-key` | required `X-API-Key` for `/api/*` (empty = locked) |
| `WEBHOOK_SIGNING_SECRET` | `dev-webhook-secret` | HMAC key for `X-VoicePilot-Signature` |
| `CLIENT_WEBHOOK_URL` | empty | where `call.completed` goes (empty disables) |
| `ALERTS_WEBHOOK_URL` | empty | where `alert.created` goes (alerts stay `pending`) |
| `LLM_API_KEY` · `LLM_BASE_URL` · `LLM_MODEL` | · / `https://api.openai.com/v1` / `gpt-4.1-mini` | OpenAI-compatible brain |
| `LLM_USE_FAKE` | `true` | `true` → `FakeLLM`, zero network |
| `RELAY_VOICE` · `RELAY_LANGUAGE` | `en-US-Journey-O` / `en-US` | ConversationRelay voice handed to Twilio |
| `DEFAULT_TIMEZONE` | `America/New_York` | default recipient timezone for the TCPA window |

## ☁️ Deployment

The image is `python:3.12-slim` running `uv sync --frozen --no-dev`; uvicorn binds `$PORT`.

**Render (blueprint)** — `render.yaml` defines the web service + free PostgreSQL (`DATABASE_URL` is wired automatically, `postgres://` schemes normalize themselves). Render → **New → Blueprint** → fill the `sync: false` secrets (`PUBLIC_BASE_URL`, Twilio credentials, `ADMIN_API_KEY`, `WEBHOOK_SIGNING_SECRET`, `CLIENT_WEBHOOK_URL`, `ALERTS_WEBHOOK_URL`, `LLM_API_KEY`). It deploys with `LLM_USE_FAKE=true` so the first boot needs nothing; for real calls flip it to `false` with real credentials.

**Fly.io**

```bash
fly launch --dockerfile Dockerfile --no-deploy
fly postgres create --name voicepilot-db
fly postgres attach voicepilot-db --app voicepilot
fly secrets set --app voicepilot PUBLIC_BASE_URL=https://voicepilot.fly.dev LLM_USE_FAKE=false LLM_API_KEY=... \
  TWILIO_ACCOUNT_SID=... TWILIO_AUTH_TOKEN=... TWILIO_FROM_NUMBER=+1... HUMAN_TRANSFER_NUMBER=+1... \
  CLIENT_WEBHOOK_URL=https://... ALERTS_WEBHOOK_URL=https://... \
  ADMIN_API_KEY=... WEBHOOK_SIGNING_SECRET=... TWILIO_VALIDATE_SIGNATURE=true
fly deploy --app voicepilot --dockerfile Dockerfile
```

**Twilio console** — point the number's Voice webhook to `${PUBLIC_BASE_URL}/webhooks/twilio/voice` and the status callback to `${PUBLIC_BASE_URL}/webhooks/twilio/status`.

## 🧪 Testing & quality

```bash
uv run pytest -q            # offline: temp SQLite per test, fakes for LLM/Twilio/webhooks
uv run ruff check . && uv run ruff format --check .
uv run pyright
```

CI runs lint + format + pyright + pytest on SQLite, **plus** a PostgreSQL 17 service job (UTC datetime roundtrips, atomic finalization claim under concurrency, duplicate webhook-delivery inserts). Coverage includes Twilio signatures and TwiML, the ConversationRelay WebSocket (interruption cancels in-flight replies), TCPA window edge cases (DST, day rollover), JSON + PDF forms, every tool, the agent loop, post-call parsing/fallback/idempotency, signed webhook retries, phone normalization, the admin API and the CLI simulator.

## ⚠️ Known limitations

- **Real calls need real accounts** — Twilio credentials, public HTTPS URL and an LLM key; the repo is ready, the final wiring is manual.
- **ConversationRelay protocol drift** — implemented from the public docs; minor version differences may need adjustment.
- **PDF forms are text-only** — `pypdf` reads embedded text; no OCR, no upload endpoint in the MVP (the bundled `forms/sample_intake.json` ships for calls).
- **No follow-up scheduler loop** — follow-ups store a TCPA-adjusted `due_at` but nothing re-checks them automatically in the MVP, and `attempts` has no cap.
- **Crash window in finalization** — the `_pending` claim recovers from concurrent finalizers, but a hard crash right after the claim leaves `outcome: null` until a manual re-finalize.
- **Single-tenant demo auth** — one shared `X-API-Key`, no per-user login or billing.

## 📚 Docs

- [Design spec (MVP)](docs/specs/2026-12-28-voicepilot-mvp-design.md) — architecture, WS protocol, contracts and decisions.
- [Requirements & traceability](docs/requirements/voice-ai-agent-expert-requisitos.md) — requirement → feature.
- [Implementation plan](docs/superpowers/plans/2026-12-28-voicepilot-mvp.md).
