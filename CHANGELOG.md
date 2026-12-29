# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.1.0] — 2026-12-29

First public MVP release: a production-shaped AI voice-intake agent on Twilio ConversationRelay.

### Added

- Twilio Voice webhooks with fail-closed `X-Twilio-Signature` validation and ConversationRelay TwiML (`<Connect><ConversationRelay>`).
- ConversationRelay WebSocket (`/ws/relay/{call_id}`) handling `setup`, `prompt`, `interrupt`, `dtmf` and `end`, with in-flight reply cancellation on interruption.
- Tool-calling agent ("Maya") with 6 tools: `lookup_caller`, `qualify_lead`, `record_form_answer`, `schedule_followup`, `alert_team`, `transfer_to_human`.
- Lead scoring (0–100) with missing-field reporting.
- Guided intake forms from JSON or PDF (`sample_intake.json` bundled).
- TCPA-compliant follow-ups: 8:00–21:00 local calling window (DST-safe), opt-out list, E.164 normalization.
- Urgent-help alerts and live `<Dial>` transfer to a human.
- Post-call `CallOutcome` extraction with deterministic fallback, atomic finalization claim and idempotent webhook delivery (HMAC-SHA256, 3 retries with backoff).
- Admin API (`X-API-Key`) with phone masking, and a redesigned HTML dashboard.
- Offline CLI simulator with 6 scripted scenarios (`qualify`, `form`, `followup`, `transfer`, `callback`, `voicemail`).
- Async SQLAlchemy data layer (SQLite in dev/tests, PostgreSQL 17 in docker-compose/CI/prod), with `postgres://` URL normalization.
- Dockerfile, docker-compose, Render blueprint (`render.yaml`), Fly.io docs and GitHub Actions CI (lint, format, pyright, pytest, PostgreSQL job).
- 200+ offline tests with fakes for LLM, Twilio and webhooks.

### Docs

- Design spec, requirements traceability, implementation plan, contributing guide, security policy, code of conduct and launch playbook.
