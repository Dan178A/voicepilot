# Security Policy

## Reporting a vulnerability

**Please do not open a public issue for security problems.**

Use GitHub's private vulnerability reporting: go to the [Security tab](https://github.com/Dan178A/voicepilot/security) → **Report a vulnerability**, or open a private report at
<https://github.com/Dan178A/voicepilot/security/advisories/new>.

Include:

- A description of the issue and its impact
- Steps to reproduce (a failing test or proof-of-concept is ideal)
- The affected version / commit
- Any suggested fix, if you have one

We'll acknowledge your report as soon as possible and keep you updated while we work on a fix. Please give us a reasonable window before public disclosure.

## Supported versions

The latest commit on the default branch receives security fixes. There are no long-term release branches at this time.

## Scope

In scope:

- Bypassing Twilio webhook signature validation (`X-Twilio-Signature`)
- Forging or replaying outbound webhooks (`X-VoicePilot-Signature`, idempotency)
- Leaking full phone numbers or transcripts through the API, dashboard, CLI or logs
- Auth bypass on `/api/*` (`X-API-Key`)
- Injection or SSRF through form parsing, LLM tool arguments or webhook URLs
- Race conditions in finalization or webhook delivery that cause duplicate or lost events

Out of scope:

- Issues that require a compromised host, database or Twilio account
- Missing hardening that is already documented as a known limitation in the README
- Findings from automated scanners without a demonstrated impact

## Security design notes

VoicePilot is **HIPAA-aware, not HIPAA-compliant**: it stores no audio, masks phone numbers at every output boundary, and signs webhooks, but a BAA and client-managed encryption are out of scope for this reference implementation. See the README's *Compliance & privacy posture* section.
