# Contributing to VoicePilot

Thanks for taking the time to contribute! 🎉 Issues, docs fixes, tests and new tools are all welcome.

## Quick setup

Requirements: Python 3.11+ and [uv](https://docs.astral.sh/uv/).

```bash
git clone https://github.com/Dan178A/voicepilot.git
cd voicepilot
uv sync
uv run python -m voicepilot.simulate --scenario qualify   # full offline call, no credentials
uv run pytest -q
```

Run the quality gates exactly as CI does before opening a PR:

```bash
uv run ruff check .
uv run ruff format --check .
uv run pyright
uv run pytest -q
```

With PostgreSQL 17 (optional, matches the CI `postgres` job):

```bash
docker compose up -d db
export DATABASE_URL=postgresql+asyncpg://voicepilot:voicepilot@localhost:5433/voicepilot
uv run pytest -q tests/test_postgres.py
```

## Project layout

| Path | What lives there |
|---|---|
| `voicepilot/agent.py` | `AgentSession`: system prompt + tool-calling loop (max 4 rounds) |
| `voicepilot/tools.py` | The 6 agent tools, lead scoring and their OpenAI schemas |
| `voicepilot/relay.py` | ConversationRelay WebSocket handling |
| `voicepilot/twilio_webhooks.py` | Signature-validated Twilio webhooks (voice, connect, status) |
| `voicepilot/followups.py` | TCPA calling window (8:00–21:00 local), DNC/opt-outs, scheduling |
| `voicepilot/postcall.py` | `CallOutcome` extraction with deterministic fallback + `finalize_call` |
| `voicepilot/webhooks.py` | Signed, idempotent, retried outbound webhook dispatcher |
| `voicepilot/repo.py` | Async repository layer (all database access) |
| `voicepilot/api.py` | Admin API (`X-API-Key`), phone masking |
| `voicepilot/simulate.py` | Offline CLI simulator with scripted scenarios |
| `tests/` | 200+ offline tests (SQLite per test, fakes for LLM/Twilio/webhooks) |

## Guidelines

- **Keep it offline-testable.** New behaviour should be covered by tests that run with no network and no credentials. Use `FakeLLM`, `FakeTwilioClient` and `httpx.MockTransport`.
- **Never leak full phone numbers.** Mask them (`***1234`) in API responses, the dashboard, CLI output and logs. Add a test that asserts the raw number is absent.
- **Respect the privacy posture.** No audio storage, no PHI in logs.
- **Style.** Ruff (lint + format) and Pyright must pass. Line length is 100.
- **Commits.** Use [Conventional Commits](https://www.conventionalcommits.org/): `feat: …`, `fix: …`, `docs: …`, `test: …`, `refactor: …`, `chore: …`.
- **One concern per PR.** Keep diffs focused and describe *why* in the PR template.

## Good first issues

Look for the [`good first issue`](https://github.com/Dan178A/voicepilot/labels/good%20first%20issue) label, or start with something on the [Roadmap](README.md#roadmap):

- Background follow-up scheduler loop
- Live dashboard refresh
- OCR for scanned PDF forms
- Docs: more simulator scenarios or a deployment walkthrough

## Opening a pull request

1. Fork the repo and create a branch: `feat/short-description` or `fix/short-description`.
2. Add tests for your change and make sure all quality gates pass.
3. Fill in the PR template — what changed, why, and how you tested it.
4. Link any related issue (`Closes #123`).

We review with kindness and aim to respond within a few days. Thanks for helping make VoicePilot better! 💜
