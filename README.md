# VoicePilot

VoicePilot is a production-shaped AI voice intake agent for a home-care agency, built on
**Twilio ConversationRelay** with a FastAPI + SQLAlchemy (async) backend. It answers inbound
calls (and places outbound follow-ups) as "Maya", qualifies leads, walks callers through an
intake form, schedules TCPA-compliant callbacks, alerts the team and transfers to a human —
then returns a summary, transcript and structured outcome to the client's system via signed
webhooks.

- Design spec: [docs/specs/2026-12-28-voicepilot-mvp-design.md](docs/specs/2026-12-28-voicepilot-mvp-design.md)
- Requirements and requirement-to-feature traceability:
  [docs/requirements/voice-ai-agent-expert-requisitos.md](docs/requirements/voice-ai-agent-expert-requisitos.md)

## The problem

A US home-care agency (BrightPath Home Care in the demo) spends hours on the phone doing the
same four things: qualifying new families, collecting intake details into a form, chasing
callbacks, and routing urgent situations to a person. VoicePilot automates the first three
end to end and hands the fourth to the team immediately:

- **Lead qualification** — collects name, phone, care needs, location, urgency and consent,
  scores the lead and reports what is still missing.
- **Guided intake form** — asks one question at a time from a JSON or PDF form definition,
  records each answer and tracks progress.
- **Follow-ups and callbacks** — schedules outbound calls inside the TCPA window
  (8:00–21:00 in the recipient's local time) and honors the opt-out/DNC list.
- **Urgent help and hand-off** — creates an alert delivered by webhook and transfers the
  live call to a human with Twilio `<Dial>`.
- **Post-call delivery** — produces a structured outcome (`CallOutcome`) plus summary and
  transcription, and POSTs it to the client's system with an HMAC-SHA256 signature, retries
  and idempotency.
- **Visibility** — an admin API protected by `X-API-Key` and a minimal public HTML dashboard;
  phone fields are always masked (`***1234`); free-text transcript/summary fields may contain
  numbers dictated by callers, and no audio is stored.

The whole demo runs offline: `FakeLLM`, `FakeTwilioClient` and mocked webhooks mean no
credentials or network access are needed to see a complete call.

## Architecture

```
 Caller -- PSTN -- Twilio Voice
                     |
                     |  POST /webhooks/twilio/voice            -> TwiML <Connect><ConversationRelay url=wss://.../ws/relay/{call_id}>
                     |  WSS  /ws/relay/{call_id}               <- setup . prompt . interrupt . dtmf . end
                     |                                          -> {"type":"text","token":...,"last":true}
                     |  POST /webhooks/twilio/connect/{id}     -> <Dial> human | <Hangup/>
                     |  POST /webhooks/twilio/status           -> updates status; finalizes when completed/failed
                     v
              FastAPI  voicepilot/
                 |-- relay.py       AgentSession (agent.py) --- LLMClient (llm.py: OpenAI-compatible | FakeLLM)
                 |                        |
                 |                        +-- tools.py: qualify_lead . record_form_answer . schedule_followup
                 |                                     alert_team . transfer_to_human . lookup_caller
                 |-- followups.py   TCPA window 8:00-21:00 local time, opt-out/DNC list (followups.py)
                 |                        +-- FollowupService -> TwilioClient.start_call (outbound REST call)
                 |-- postcall.py    CallOutcome (LLM -> strict JSON, deterministic fallback)
                 |-- webhooks.py    signed POSTs with retries and idempotency
                 |                        |-- call.completed -> Client CRM / app  (X-VoicePilot-Signature)
                 |                        +-- alert.created  -> Team alerts channel
                 |-- api.py         GET /api/calls . /api/calls/{id} . /api/leads . /api/alerts  (X-API-Key)
                 |-- dashboard.py   GET /  (HTML table, masked phones)
                 +-- SQLAlchemy async: SQLite in dev/tests . PostgreSQL 17 in docker-compose/CI/prod
```

Call flow in short: Twilio terminates the call, validates our webhook, and opens a
ConversationRelay WebSocket; Twilio does speech recognition and text-to-speech (ElevenLabs
voices can be selected via `RELAY_VOICE`) and sends us text prompts. Our `AgentSession` runs a
tool-calling loop against any OpenAI-compatible chat-completions endpoint. When the call ends,
`finalize_call` summarizes the transcript once and hands the outcome to `WebhookDispatcher`.

## Why Twilio ConversationRelay

**Recommended for this use case.** Twilio owns the telephony, ASR, TTS and barge-in handling;
our server only exchanges JSON text over a WebSocket. That means:

- the business logic — tools, lead scoring, TCPA window, opt-outs, persistence, webhooks —
  stays in Python and is fully testable without telephony (see `tests/`);
- far less failure surface than bridging raw audio yourself (Media Streams): no audio
  buffers, jitter, codec or VAD tuning in our process;
- native Twilio features we need: `<Dial>` transfer, status callbacks, outbound REST calls,
  request signature validation, and ElevenLabs-quality voices through `RELAY_VOICE`;
- the LLM is an adapter (`OpenAICompatibleLLM`: `LLM_BASE_URL` + `LLM_MODEL`), so the brain
  can be swapped for any OpenAI-compatible provider without touching the voice layer.

**When to pick ElevenLabs Agents instead:** if the priority is the fastest possible launch on
a managed platform (hosted agent configuration, voices and telephony integrations built in)
and you do not need custom orchestration, a custom database/TCPA engine or signed webhooks in
your own backend. Trade-off: less control over the tool loop, data path and compliance logic.

**When to pick OpenAI Realtime instead:** if you need native speech-to-speech with the lowest
latency and the richest prosody, and you are prepared to own the raw audio pipeline
(WebRTC/Media Streams bridging, interruption and state handling). Trade-off: more moving parts
and more audio engineering than the text-only ConversationRelay contract.

For a phone-first intake workflow where correctness, TCPA compliance and clean webhook/API
integration matter more than milliseconds of prosody, ConversationRelay is the pragmatic
choice.

## Quickstart

Requirements: Python 3.11+ and [uv](https://docs.astral.sh/uv/).

```bash
uv sync
uv run python -m voicepilot.simulate --scenario qualify
uv run uvicorn voicepilot.main:app --port 8185
# dashboard: http://localhost:8185/   health: http://localhost:8185/health
```

Docker Compose (app + PostgreSQL 17):

```bash
docker compose up --build
# app: http://localhost:8000/  (Postgres is published on localhost:5433)
```

### Offline simulator

`voicepilot.simulate` replays a scripted call through the real `AgentSession`, tools,
`finalize_call` and `WebhookDispatcher`, using `FakeLLM`, `FakeTwilioClient` and an
`httpx.MockTransport` webhook receiver. It prints the conversation, lead, outcome and signed
webhook deliveries and exits with code 0:

```bash
uv run python -m voicepilot.simulate --scenario qualify
uv run python -m voicepilot.simulate --scenario transfer --db sqlite+aiosqlite:///./voicepilot.db
```

| Scenario | What it demonstrates | Expected outcome |
|---|---|---|
| `qualify` | lead qualification, scoring and partial updates | `qualified` |
| `form` | 7-field intake form + callback scheduling | `callback_requested` |
| `followup` | busy caller asks for a callback (TCPA-scheduled) | `callback_requested` |
| `transfer` | urgent fall risk: alert + transfer to a human | `transferred` |
| `callback` | services/pricing question, callback tomorrow | `callback_requested` |
| `voicemail` | call reaches an answering machine | `voicemail` |

`--db` is an optional SQLAlchemy URL; without it a temporary SQLite file is created and
removed. Run the simulator against `sqlite+aiosqlite:///./voicepilot.db` (the server's default
database) to see simulated calls in the dashboard and admin API.

## Environment variables

Copy `.env.example` to `.env` and adjust. Settings are read from the environment / `.env`
with flat names (no prefix).

| Variable | Default | Purpose |
|---|---|---|
| `APP_NAME` | `voicepilot` | Service name reported by `/health` |
| `ENV` | `dev` | Environment label (`dev`, `staging`, `prod`) |
| `DATABASE_URL` | `sqlite+aiosqlite:///./voicepilot.db` | Async SQLAlchemy URL; use `postgresql+asyncpg://...` in production (`postgres://` and `postgresql://` are normalized to `postgresql+asyncpg://`) |
| `PUBLIC_BASE_URL` | `http://localhost:8000` | Public HTTPS base URL; used to sign/validate Twilio webhooks and build `wss://` relay URLs |
| `TWILIO_ACCOUNT_SID` | empty | Twilio account SID (enables real outbound calls) |
| `TWILIO_AUTH_TOKEN` | empty | Twilio auth token; also used to validate `X-Twilio-Signature` |
| `TWILIO_FROM_NUMBER` | `+15550100000` | Twilio sender number for outbound follow-up calls (E.164) |
| `TWILIO_VALIDATE_SIGNATURE` | `true` | Validate `X-Twilio-Signature` on Twilio webhooks (keep `true` in production) |
| `HUMAN_TRANSFER_NUMBER` | `+15550100001` | Number dialed by `<Dial>` when a transfer is requested |
| `ADMIN_API_KEY` | `dev-admin-key` | Required `X-API-Key` header for `/api/*`; empty disables access |
| `WEBHOOK_SIGNING_SECRET` | `dev-webhook-secret` | HMAC-SHA256 key for outbound `X-VoicePilot-Signature` |
| `CLIENT_WEBHOOK_URL` | empty | Where `call.completed` is delivered; empty disables delivery |
| `ALERTS_WEBHOOK_URL` | empty | Where `alert.created` is delivered; empty leaves alerts `pending` |
| `LLM_API_KEY` | empty | API key for the OpenAI-compatible LLM; empty forces `FakeLLM` |
| `LLM_BASE_URL` | `https://api.openai.com/v1` | OpenAI-compatible chat-completions base URL |
| `LLM_MODEL` | `gpt-4.1-mini` | Model name passed to the LLM |
| `LLM_USE_FAKE` | `true` | `true` uses `FakeLLM` (no network); set `false` with `LLM_API_KEY` for real replies |
| `RELAY_VOICE` | `en-US-Journey-O` | ConversationRelay voice passed in TwiML |
| `RELAY_LANGUAGE` | `en-US` | ConversationRelay language passed in TwiML |
| `DEFAULT_TIMEZONE` | `America/New_York` | Default recipient timezone for the TCPA calling window |

## HTTP and WebSocket endpoints

| Method and path | Auth | Behavior |
|---|---|---|
| `GET /health` | public | `200` `{"status":"ok","service":"voicepilot","components":{"database":"ok","llm":"fake"\|"configured","twilio_signature_validation":true\|false}}`; `503` with `"status":"degraded"` and `"database":"error"` when the `SELECT 1` database check fails. |
| `POST /webhooks/twilio/voice[?followup_id=...]` | Twilio signature | Form-encoded `CallSid`, `From`, `To`. Validates `X-Twilio-Signature` against `{PUBLIC_BASE_URL}{path}[?query]`; invalid or missing `TWILIO_AUTH_TOKEN` -> `403`; missing/empty `From` or `To` -> `400 {"detail":"missing From/To"}` without creating a call. Creates (or reuses by `CallSid`) the call and returns XML `<Response><Connect action="{base}/webhooks/twilio/connect/{call_id}"><ConversationRelay url="{wss}/ws/relay/{call_id}" voice="..." language="..." /></Connect></Response>`. With `followup_id`, the call is `outbound` and a still-`scheduled` follow-up becomes `placed`. |
| `POST /webhooks/twilio/connect/{call_id}` | Twilio signature | After the relay closes. If `transfer_requested` -> `<Response><Dial>{HUMAN_TRANSFER_NUMBER}</Dial></Response>` with status `transferred` and `ended_at` set; otherwise `<Response><Hangup/></Response>` and status `completed` (idempotent). |
| `POST /webhooks/twilio/status` | Twilio signature | `CallSid`, `CallStatus`. Updates status by `twilio_call_sid` monotonically: `completed`/`failed`/`transferred` are terminal and never overwritten, and `in_progress` is never downgraded back to `queued` (a transferred call keeps its status). On `completed`/`failed` with no `outcome_json`, runs `finalize_call`. |
| `WS /ws/relay/{call_id}` | none (unguessable call id) | ConversationRelay protocol: `setup` -> greeting; `prompt` -> agent reply (prompts with `last: false` are ignored as partial transcripts; malformed frames are ignored); `interrupt` cancels the in-flight reply and records `caller interrupted`; `dtmf` recorded; `end`/disconnect marks the call completed and finalizes it once. When a tool requested a transfer, the server sends `{"type":"end","handoffData":"{\"reason\": ...}"}` after the reply and closes the socket so Twilio calls `/connect/{call_id}` (`<Dial>`); the call is not overwritten to `completed`. |
| `GET /api/calls?limit=50` | `X-API-Key` | `[{id, direction, from_number, to_number, status, started_at, ended_at, outcome, summary}]`, newest first; `limit` clamped to 1–200. Phones masked (`***1234`). |
| `GET /api/calls/{call_id}` | `X-API-Key` | `{call, transcript:[{role, text, interrupted, created_at}], lead, form_answers:{form_id:{field:answer}}, followups:[{id, phone, reason, status, due_at, attempts}], alerts:[{id, kind, message, status, created_at}]}`. `404 {"detail":"call not found"}` if unknown. |
| `GET /api/leads` | `X-API-Key` | List of `{id, full_name, phone, care_needs, state, urgency, qualified, score}` with masked phones. |
| `GET /api/alerts` | `X-API-Key` | List of `{id, call_id, kind, message, status, created_at}`. |
| `GET /` | public | Minimal HTML dashboard: recent calls (max 50) with masked phones, status, outcome label and summary. No JavaScript. |

API key checks use `hmac.compare_digest`; a missing or wrong `X-API-Key` returns
`401 {"detail":"invalid api key"}` (an empty configured key rejects everything).

The post-call summary LLM writes a `CallOutcome`: `intent`, `summary`, `outcome`, `urgency`,
`needs_followup`, `key_points`, `red_flags`. `outcome` is one of `qualified`,
`callback_requested`, `transferred`, `information_only`, `not_qualified`, `voicemail`,
`unknown`.

## Agent tools

| Tool | Arguments | Effect | Returns |
|---|---|---|---|
| `lookup_caller` | `{phone}` | Normalizes the phone to E.164 and finds the latest lead with that phone | `{"found": bool, "full_name"?, "care_needs"?, "state"?}`; invalid phone -> `{"ok": false, "error": "invalid phone"}` |
| `qualify_lead` | `{full_name?, phone?, relationship?, care_needs?, state?, zip?, urgency?: high\|medium\|low\|none, consent?: bool}` | Upserts the call's lead (normalizing a supplied phone to E.164), merges partial updates, computes `lead_score()` | `{"ok": true, "qualified": bool, "score": int, "missing_fields": [...]}`; invalid phone -> `{"ok": false, "error": "invalid phone"}` |
| `record_form_answer` | `{field_key, answer}` | Validates the field against the loaded form and saves the answer | `{"ok": true, "saved": true, "progress": "3/7", "next_question": "..."\|null}`; unknown field -> `{"ok": false, "error": "unknown field: ..."}` |
| `schedule_followup` | `{phone, reason, due_in_hours?: number}` | Normalizes the phone to E.164, then `FollowupService.schedule` (opt-out check + TCPA window) | `{"ok": true, "scheduled": true, "followup_id", "due_at": "<iso utc>"}`; opted out -> `{"ok": true, "scheduled": false, "reason": "opted_out"}`; invalid phone -> `{"ok": false, "error": "invalid phone"}` |
| `alert_team` | `{message, urgency?: high\|medium\|low}` | Creates an `urgent_help` alert and delivers it via `alerts_webhook_url` when configured | `{"ok": true, "alert_id", "sent": bool}` |
| `transfer_to_human` | `{reason}` | Marks the call `transfer_requested` with a handoff reason; the relay then sends `{"type":"end","handoffData":...}` after the reply and closes the socket | `{"ok": true, "transfer": "requested"}` |

Lead scoring: `full_name` 20, `phone` 20, `care_needs` 20, `state` 15, `zip` 15,
`urgency in {high, medium}` 10. A lead is `qualified` when `full_name`, `phone`, `care_needs`
are present and `urgency != "none"`.

## TCPA, DNC and privacy

- **Calling window** — outbound follow-ups are only placed between 8:00 and 21:00 in the
  recipient's local timezone (`CALLING_START = 08:00`, `CALLING_END = 21:00`, exclusive).
  The window is applied when scheduling (`next_calling_window`) and checked again at dial
  time in `FollowupService.place`: a due follow-up that falls outside the window is deferred
  to the next 8:00 local instead of being dialed.
- **Opt-out / DNC** — phones in the `opt_outs` table are never scheduled (`schedule` returns
  `None`, the tool reports `opted_out`) and a queued follow-up is marked `skipped` at
  placement time. Phone numbers are normalized to E.164 (`voicepilot/phone.py`) at the tool,
  follow-up and repository boundaries, so `"(305) 555-0123"`, `"3055550123"` and
  `"+13055550123"` all match the same opt-out, lead and follow-up records.
- **Masked phones** — phone fields in the admin API, dashboard and simulator output are
  masked to their last four digits (`***1234`); full numbers exist only in the database where
  needed for dialing and lookups, and are not printed by logs or the CLI. Free-text
  transcript/summary fields are not redacted and may contain phone numbers dictated by
  callers. Outbound `call.completed` payloads carry the full `from_number` for the client's
  own CRM matching (signed, over TLS).
- **No audio stored** — VoicePilot stores text turns only; call audio is handled by Twilio
  and never saved by our service. The greeting tells callers the call is handled by an AI
  assistant and may be recorded for quality.
- **Webhook authenticity** — inbound Twilio webhooks are validated against
  `X-Twilio-Signature` and fail closed when `TWILIO_AUTH_TOKEN` is missing. Outbound
  webhooks carry `X-VoicePilot-Signature`, the hex HMAC-SHA256 of the exact request body
  keyed with `WEBHOOK_SIGNING_SECRET`; verify it with `voicepilot.security.verify_signature`.
  Deliveries are idempotent (`call.completed:{call_id}`) and made up to 3 attempts
  (1 initial + 2 retries) with backoff on network errors, 5xx and 429; other 4xx responses
  fail without retry.
- **HIPAA-aware, not HIPAA-compliant** — the MVP minimizes PHI exposure (masked phones, no
  audio, no phone numbers in logs), but there is no BAA, no field-level encryption and no
  retention policy yet. A BAA with Twilio and the LLM provider plus client-managed encryption
  are the next step before handling real PHI.

## Testing and quality

```bash
uv run pytest -q
uv run ruff check .
uv run ruff format --check .
uv run pyright
```

All tests are offline: a temporary SQLite database per test, `FakeLLM` or `httpx.MockTransport`
for the LLM, webhooks and an in-memory `FakeTwilioClient`. Coverage includes Twilio signature
validation and TwiML, the ConversationRelay WebSocket (greeting, prompt/reply, interruption
cancelling in-flight replies, finalization on end), TCPA window edge cases (DST, day
rollover), JSON and PDF forms, every tool (success, unknown field, exception -> JSON error),
the agent tool loop/max rounds, post-call parsing/fallback/idempotency, signed webhook
retries, phone normalization to E.164, the admin API (401/200/404, masking), the dashboard
(masked phones only) and the CLI simulator for every scenario. CI (`.github/workflows`) runs
lint, format, pyright and pytest plus a PostgreSQL 17 job (`pytest -k "not slow"` with
`DATABASE_URL=postgresql+asyncpg://voicepilot:voicepilot@localhost:5432/voicepilot`) that
runs `tests/test_postgres.py` against a real PostgreSQL 17 service (call/turn UTC datetime
roundtrip, leads/form answers/opt-outs, atomic finalization claim and concurrent
`finalize_call`, and duplicate webhook-delivery inserts). Locally that module is skipped
unless `DATABASE_URL` points at PostgreSQL.

## Deployment

### Production environment variables

Set these on whichever platform you use:

```text
DATABASE_URL=postgresql+asyncpg://<user>:<password>@<host>:5432/<database>
LLM_USE_FAKE=false
LLM_API_KEY=<key>                          # plus optional LLM_BASE_URL / LLM_MODEL
TWILIO_ACCOUNT_SID=<sid>
TWILIO_AUTH_TOKEN=<token>
TWILIO_FROM_NUMBER=+1XXXXXXXXXX
HUMAN_TRANSFER_NUMBER=+1XXXXXXXXXX
PUBLIC_BASE_URL=https://<public-host>
CLIENT_WEBHOOK_URL=https://<client-crm>/voicepilot/webhook
ALERTS_WEBHOOK_URL=https://<team-alerts>/hook
ADMIN_API_KEY=<long random secret>
WEBHOOK_SIGNING_SECRET=<long random secret>
TWILIO_VALIDATE_SIGNATURE=true
```

`ENV=prod`, `RELAY_VOICE`, `RELAY_LANGUAGE` and `DEFAULT_TIMEZONE` can stay at their defaults.
In Twilio, point the phone number's Voice webhook (HTTP POST) to
`${PUBLIC_BASE_URL}/webhooks/twilio/voice` and the status callback to
`${PUBLIC_BASE_URL}/webhooks/twilio/status`.

### Render (Blueprint)

[`render.yaml`](render.yaml) defines a free Docker web service (`voicepilot`, health check
`/health`) plus a free PostgreSQL database (`voicepilot-db`). Push the repository to GitHub,
then in Render choose **New -> Blueprint**, select the repo and fill in the `sync: false`
secrets (`PUBLIC_BASE_URL`, Twilio credentials, `HUMAN_TRANSFER_NUMBER`, `ADMIN_API_KEY`,
`WEBHOOK_SIGNING_SECRET`, `CLIENT_WEBHOOK_URL`, `ALERTS_WEBHOOK_URL`, `LLM_API_KEY`). The
blueprint works as-is: `DATABASE_URL` is wired to the database's `connectionString`, and the
app normalizes Render's `postgres://` / `postgresql://` URL to the `postgresql+asyncpg://`
async driver scheme automatically (`Settings._normalize_database_url`).

`LLM_USE_FAKE` is pinned to `"true"` in `render.yaml` so the first deploy works without any
credentials (the service answers with the `FakeLLM`). **For production**, change that value
to `"false"` in `render.yaml` and redeploy the blueprint, and make sure the production values
are set on the `voicepilot` service: `LLM_API_KEY`, `TWILIO_ACCOUNT_SID`,
`TWILIO_AUTH_TOKEN`, `TWILIO_FROM_NUMBER`, `HUMAN_TRANSFER_NUMBER`, `PUBLIC_BASE_URL`
(`https://<service>.onrender.com`), `CLIENT_WEBHOOK_URL`, `ALERTS_WEBHOOK_URL`,
`ADMIN_API_KEY` and `WEBHOOK_SIGNING_SECRET`. The `sync: false` entries are filled in the
Render dashboard (or when the blueprint is first created); the `value:` entries such as
`LLM_USE_FAKE` are Blueprint-managed, so they are changed by editing `render.yaml` and
redeploying. Free services sleep when idle, so the first request after a pause is slow; run
the simulator locally to see the call flow without any cloud dependency.

### Fly.io

```bash
fly launch --dockerfile Dockerfile --no-deploy
fly postgres create --name voicepilot-db
fly postgres attach voicepilot-db --app voicepilot   # sets DATABASE_URL; postgres:// is normalized to postgresql+asyncpg://
fly secrets set --app voicepilot \
  PUBLIC_BASE_URL=https://voicepilot.fly.dev \
  LLM_USE_FAKE=false LLM_API_KEY=... \
  TWILIO_ACCOUNT_SID=... TWILIO_AUTH_TOKEN=... TWILIO_FROM_NUMBER=+1... \
  HUMAN_TRANSFER_NUMBER=+1... \
  CLIENT_WEBHOOK_URL=https://... ALERTS_WEBHOOK_URL=https://... \
  ADMIN_API_KEY=... WEBHOOK_SIGNING_SECRET=... TWILIO_VALIDATE_SIGNATURE=true
fly deploy --app voicepilot --dockerfile Dockerfile
```

The image is `python:3.12-slim` with `uv sync --frozen --no-dev`; uvicorn binds to `$PORT`
(set `[env] PORT = "8000"` in `fly.toml` if needed).

### Docker Compose with PostgreSQL

```bash
docker compose up --build
curl http://localhost:8000/health
```

`docker-compose.yml` starts `postgres:17-alpine` and the app with
`DATABASE_URL=postgresql+asyncpg://voicepilot:voicepilot@db:5432/voicepilot`; the database is
also exposed on host port `5433`. Tables are created automatically on startup.

## Demo and video script (2–3 minutes)

**0:00–0:20 — Problem.** "A home-care agency misses and repeats intake calls all day. VoicePilot
answers with Maya, qualifies the lead, walks through the intake form, schedules callbacks within
TCPA hours, alerts the team and transfers urgent calls to a person — then sends a signed result
back to the CRM."

**0:20–0:55 — Offline call replay.**

```bash
uv run python -m voicepilot.simulate --scenario qualify --db sqlite+aiosqlite:///./voicepilot.db
uv run python -m voicepilot.simulate --scenario transfer
```

Show the `Caller:` / `Maya:` turns, the masked `Lead: {...}` (score 100, `qualified: true`),
the `Outcome: {...}` JSON and `Webhook: call.completed -> 200 (signed)` (and `alert.created`
for `transfer`). Point out that it ran with no API keys.

**0:55–1:30 — Server, dashboard and admin API.**

```bash
uv run uvicorn voicepilot.main:app --port 8185
# browser: http://localhost:8185/        -> masked table: ***0001, completed, qualified, summary
curl -s -H "X-API-Key: dev-admin-key" http://localhost:8185/api/calls
curl -s -H "X-API-Key: dev-admin-key" http://localhost:8185/api/calls/<call_id>
curl -s -H "X-API-Key: dev-admin-key" http://localhost:8185/api/leads
curl -s -o /dev/null -w "%{http_code}\n" http://localhost:8185/api/calls   # 401
```

Show the call detail JSON: transcript, lead, form answers, follow-ups and alerts, with every
phone masked.

**1:30–2:05 — Signed webhooks.** Explain `X-VoicePilot-Signature = hex(HMAC-SHA256(body))`
and verify a captured body on the receiver side:

```bash
uv run python - <<'PY'
from voicepilot.security import verify_signature

body = b'{"event":"call.completed","call_id":"...","from_number":"+15551230001","summary":"...","outcome":{...}}'
signature = "<X-VoicePilot-Signature header from the request>"
print(verify_signature("dev-webhook-secret", body, signature))  # True for the exact bytes
PY
```

Mention retries (3 attempts with backoff on 5xx/429/network) and idempotency by
`call.completed:{call_id}`.

**2:05–2:40 — TCPA follow-up window.**

```bash
uv run python -m voicepilot.simulate --scenario followup
uv run python - <<'PY'
from datetime import UTC, datetime
from voicepilot.followups import is_within_calling_window, next_calling_window

late = datetime(2027, 1, 5, 2, 30, tzinfo=UTC)  # 21:30 on Jan 4 in New York
print(is_within_calling_window(late, "America/New_York"))  # False
print(next_calling_window(late, "America/New_York"))       # 13:00 UTC = 08:00 local, Jan 5
PY
```

Close with deployment (`render.yaml` blueprint or `docker compose up --build`) and the
HIPAA-aware privacy posture (masked phones, no audio stored, BAA next).

## Known limitations

- **Real calls need real accounts.** Connecting a live phone number requires a Twilio number
  and credentials, a public HTTPS URL and an LLM key; the repository is ready, but the final
  wiring (Twilio console webhook URLs, `PUBLIC_BASE_URL`) is manual.
- **ConversationRelay protocol drift.** The WebSocket handling follows the public
  ConversationRelay documentation; small version differences may need adjustment when the
  first real number is connected.
- **PDF extraction is text-only.** `pypdf` reads embedded text from text-based PDFs, not
  scanned forms (OCR is out of scope). The PDF loader (`form_from_pdf`) exists and is tested,
  but there is no upload endpoint in the MVP; calls use the bundled
  `forms/sample_intake.json` (7 fields).
- **Stale finalization marker.** Before summarizing, `finalize_call` atomically writes
  `{"_pending": true}` to `calls.outcome_json` so that concurrent finalizers (relay `end` vs
  Twilio `/status`) run the LLM and webhook exactly once. If summarizing or delivering
  raises, the claim is released so a later finalize can retry. If the process crashes after
  that claim and before the outcome is saved, the call stays pending: later finalize attempts
  return without work, and the API/dashboard show `outcome: null` / `—`. There is no
  automatic stale-claim expiry in the MVP; recovery is to clear `calls.outcome_json` to
  `NULL` for that call (one-off SQL or script) and then trigger finalization again: resend
  the Twilio `POST /webhooks/twilio/status` webhook as a validly signed request, or run a
  one-off script that calls `finalize_call` for the call.
- **No follow-up scheduler or attempt cap.** Follow-ups are stored with a TCPA-adjusted
  `due_at` and `FollowupService.place()` re-checks the window and opt-out list at dial time
  (and only dials follow-ups still in `scheduled` status), but nothing in the MVP runs a
  background loop that calls `place()` when a follow-up comes due; `attempts` is counted on
  every placed call without a maximum-attempts limit.
- **Default brain is fake.** With `LLM_USE_FAKE=true` (or no `LLM_API_KEY`) the agent replies
  with `FakeLLM` defaults; set `LLM_USE_FAKE=false` and `LLM_API_KEY` for real conversations.
- **Single-tenant demo auth.** The admin API has one shared `X-API-Key` and the dashboard is
  public (masked phones only) per spec — there is no per-user login, billing or CRM-specific
  integration in the MVP.
- **HIPAA.** No audio is stored and logs avoid full phone numbers, but formal HIPAA
  compliance (BAA, managed encryption, retention) is a follow-up step with the client.
