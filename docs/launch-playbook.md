# VoicePilot launch playbook

How to give VoicePilot its best shot at GitHub stars, GitHub Trending and long-term discovery.

> **Reality check:** stars come from distribution (people seeing it) × quality (people believing it's useful).
> The repo side is done — great README, demo, license, tests, CI. This playbook is about the distribution side.
> There is no honest shortcut: never buy stars or use star rings — GitHub removes them and it can get the repo flagged.

---

## 0. Prerequisites (30 minutes)

1. **Merge `feat/mvp` → `main`** and make `main` the default branch:
   ```bash
   git checkout main
   git merge --ff-only feat/mvp
   git push origin main
   gh repo edit Dan178A/voicepilot --default-branch main
   ```
2. **Enable GitHub Pages** (Settings → Pages → Source: **GitHub Actions**). The `Deploy landing page` workflow publishes `site/` to <https://dan178a.github.io/voicepilot/>.
3. **Upload the social preview** (Settings → General → Social preview → upload `assets/social-preview.png`). GitHub has no API for this — it's a 10-second manual step, and it makes every link look professional.
4. **Create the first release** (creates a tag, shows "v0.1.0 · Latest" on the repo page):
   ```bash
   git tag -a v0.1.0 -m "VoicePilot v0.1.0 — AI voice intake agent (MVP)"
   git push origin v0.1.0
   gh release create v0.1.0 --title "VoicePilot v0.1.0 — AI voice intake agent" --notes-file CHANGELOG.md
   ```
5. **Enable Discussions** (Settings → Features → Discussions) and create a "Show and tell" category.
6. **Pin the repository** on your GitHub profile (Profile → Customize your pins).
7. **Deploy the live demo** (Render → New → Blueprint → pick the repo, or the Deploy to Render button in the README). It boots with `LLM_USE_FAKE=true`, zero credentials needed. Put the URL in the repo's *Website* field:
   ```bash
   gh repo edit Dan178A/voicepilot --homepage "https://voicepilot.onrender.com"
   ```
   (Use the URL Render gives you. Add the URL to the README's Quickstart too.)

Repo metadata is already set by the maintainer:

- **Description:** `Open-source AI voice intake agent on Twilio ConversationRelay — 6 agent tools, TCPA-safe callbacks, signed webhooks. Offline-testable, 209 tests, zero credentials needed.`
- **Topics:** `twilio`, `conversationrelay`, `voice-ai`, `voice-agent`, `ai-agents`, `llm`, `function-calling`, `fastapi`, `python`, `twilio-voice`, `webhooks`, `tcpa`, `home-care`, `sqlalchemy`, `postgresql`, `openai`, `docker`, `render`

---

## 1. How GitHub Trending actually works

- Trending ranks repositories by **stars gained in a short window** (hourly/daily), filtered by language and spoken language.
- A repo created recently gets a "new repo" boost. **Launch in the first days/weeks after publishing**, not months later.
- A single spike of ~50–150 stars in a day from several different referrers can put a small Python repo on the daily Trending list. Front-page HN or a popular subreddit usually does it.
- After Trending, the compounding effect is **awesome-lists**, search, and Google/LLM indexing (the README and docs are already keyword-rich).
- Weekends are noisy; **Tuesday–Thursday, 8:00–10:00 US Eastern** is the usual sweet spot for developer audiences.

---

## 2. Launch week plan

### Day 1 — warm up (soft launch)

- Post on **LinkedIn** (personal profile) and **X/Twitter**: tell the build story, attach `assets/demo.gif` or the social preview, link the repo + live landing page.
- Ask 3–5 developer friends/colleagues to try the simulator and give honest feedback (not to star it blindly — real feedback produces real stars).
- Fix anything they stumble on.

### Day 2 — Hacker News (biggest upside)

- Submit **Show HN** around 8:00–9:30 ET (Tue–Thu). Title options:
  - `Show HN: VoicePilot – an AI voice intake agent with offline tests and signed webhooks`
  - `Show HN: Open-source Twilio ConversationRelay voice agent in pure Python`
- URL: `https://github.com/Dan178A/voicepilot` (or the landing page).
- **Be present in the comments.** HN rewards technical honesty. Likely questions and honest answers:
  - *"Why not ElevenLabs Agents / Vapi / Retell?"* → They're managed platforms; this is a self-hostable reference for the business logic + compliance layer. The README explains the tradeoff.
  - *"Is this HIPAA compliant?"* → No — HIPAA-aware, not compliant; no audio stored, masked phones, BAA is the next step.
  - *"Does it actually make calls?"* → Yes with Twilio credentials + public HTTPS; the repo ships ready and the final wiring is manual (documented).
  - *"Is the demo fake/scripted?"* → The landing demo is scripted (like the CLI simulator); the real agent loop is tested against fakes, and the Twilio adapter is implemented from public docs.
- Do **not** ask friends to upvote — HN detects voting rings and penalizes the domain.

### Day 2–3 — Reddit (pick 2–3, follow each sub's self-promo rules)

- **r/twilio** — "Built an open-source ConversationRelay voice intake agent (FastAPI + tools + signed webhooks) — feedback welcome."
- **r/FastAPI** — "Reference implementation: FastAPI + async SQLAlchemy + WebSocket AI agent, 209 tests, offline simulator."
- **r/selfhosted** — focus on self-hosting, no audio stored, privacy posture.
- **r/homecare / r/CaregiverSupport** — *don't* post there; the product is for agencies, and self-promo is unwelcome. Skip it.
- **r/coolgithubprojects** — straightforward "Cool project: VoicePilot".
- Lead with the live landing page; put the repo in the comments/body.

### Day 3–4 — Developer communities

- **X/Twitter thread** (attach GIF, tag `@twilio` — don't beg for engagement):
  1. "I built an open-source AI voice intake agent on Twilio ConversationRelay. It answers the phone as 'Maya', qualifies leads, fills intake forms, schedules TCPA-safe callbacks and sends signed webhooks. Here's what's inside 🧵"
  2. "The demo is fake-LLM only — the real agent loop is tested with 209 offline tests, incl. a PostgreSQL 17 CI job."
  3. "The boring parts are done: atomic finalization, idempotent webhook retries, DST-aware TCPA window, E.164 normalization, masked phones."
  4. "Zero credentials to run: `uv sync && uv run python -m voicepilot.simulate --scenario qualify`."
  5. "Live demo + source ↓ (star if useful!)"
- **dev.to / Hashnode**: post a technical article, e.g. *"Building a production-shaped voice AI agent on Twilio ConversationRelay"* — architecture, the 5 traps (webhook signatures, interruption, idempotency, TCPA, phone masking), and a link to the repo. Technical articles rank on Google forever.
- **Discord/Slack** communities for Twilio, FastAPI, AI agents — share in `#showcase` / `#projects` channels only, with a one-line description and the landing link.
- **Product Hunt** (optional): "VoicePilot — open-source AI voice intake agent for home care". Schedule for 12:01 AM PT. Have the live demo / landing page ready and reply to every comment.

### Ongoing — backlinks that keep stars coming

- Submit to relevant **awesome lists** (open a small PR):
  - `awesome-twilio` / `awesome-voice-ai` / `awesome-conversational-ai` / `awesome-ai-agents` (find the current ones via GitHub search) — follow each list's contribution format.
- Add **"Built with VoicePilot"** section to the README once someone builds on it.
- Write follow-up posts for each roadmap feature (scheduler loop, dashboard live refresh) — each is a fresh sharing opportunity.
- Answer questions on Stack Overflow / r/twilio about ConversationRelay and link the repo only when genuinely helpful.

---

## 3. Launch copy (ready to paste)

### Hacker News — Show HN

**Title:** `Show HN: VoicePilot – open-source AI voice intake agent on Twilio ConversationRelay`

**First comment:**

> Hi HN — I built VoicePilot, an open-source reference for the "boring" half of a voice AI agent: the business logic after the LLM says hello.
>
> It answers inbound calls as "Maya" via Twilio ConversationRelay, runs a tool-calling loop (qualify lead, record form answers, schedule callback, alert, transfer to human), enforces a TCPA-style calling window (8:00–21:00 local, DST-aware), and delivers a structured CallOutcome to your CRM with HMAC-signed, idempotent webhooks that retry.
>
> The whole thing is pure Python + FastAPI + async SQLAlchemy and runs completely offline with fakes — 209 tests, zero API keys needed. There's also a CLI simulator that replays full calls and a landing page where you can watch the same scenarios play in the browser: https://dan178a.github.io/voicepilot/
>
> It's MIT licensed. I'd love feedback on the architecture, especially the webhook/compliance layer. (Not HIPAA compliant — no audio is stored, phones are masked, and a BAA is out of scope for this reference.)
>
> Repo: https://github.com/Dan178A/voicepilot

### Reddit — r/twilio

**Title:** `Open-source Twilio ConversationRelay voice agent — FastAPI, 6 tools, signed webhooks, offline simulator (feedback welcome)`

**Body:**

> I've been building an AI voice intake agent for a home-care agency on top of ConversationRelay and open-sourced the reference implementation. It handles: voice webhooks with signature validation, the relay WebSocket, a tool-calling loop (lead scoring, JSON/PDF intake forms, TCPA-safe callback scheduling, alerts, live transfer), structured post-call outcomes, and HMAC-signed idempotent webhooks to a CRM.
>
> Everything runs offline with a CLI simulator (`uv run python -m voicepilot.simulate --scenario qualify`) — no Twilio account or API keys needed to try the agent logic. 209 tests, CI on SQLite + PostgreSQL 17.
>
> Live interactive demo: https://dan178a.github.io/voicepilot/  
> Code (MIT): https://github.com/Dan178A/voicepilot
>
> Happy to answer questions about the ConversationRelay protocol or the compliance bits. What would you add?

### X/Twitter (single post)

> Open-sourced VoicePilot: an AI voice intake agent on Twilio ConversationRelay.
>
> ✅ 6 function-calling tools
> ✅ TCPA-safe callbacks (8:00–21:00 local)
> ✅ HMAC-signed, idempotent webhooks
> ✅ 209 offline tests, zero API keys
>
> Watch a call: https://dan178a.github.io/voicepilot/
> Code (MIT): https://github.com/Dan178A/voicepilot

### LinkedIn

> I just open-sourced VoicePilot — a production-shaped AI voice intake agent built on Twilio ConversationRelay, FastAPI and async SQLAlchemy.
>
> What makes it interesting isn't the LLM prompt — it's everything around it:
> • 6 tools for lead qualification, intake forms, TCPA-safe callbacks, alerts and live transfer
> • Signed, idempotent outbound webhooks with retries
> • Atomic post-call finalization with a structured outcome
> • 209 offline tests and a CLI simulator that runs with zero credentials
> • Docker, docker-compose, Render and Fly.io deployment
>
> You can watch a scripted call play in your browser: https://dan178a.github.io/voicepilot/
> Source (MIT): https://github.com/Dan178A/voicepilot
>
> Feedback and PRs welcome! What would you want to see next?

---

## 4. After launch — measure and iterate

- **GitHub Insights → Traffic** (last 14 days): views, clones, referrers. Double down on the referrer that converts best.
- **Stars vs. traffic ratio:** if traffic is high but stars are low, the README/landing isn't convincing; if stars are high per visitor, it's a distribution problem.
- **Issues and Discussions:** respond fast — an active maintainer is the strongest retention signal.
- Keep the README's top section fresh (GIF, demo link, one-line pitch).
- Add a **star history** chart to the README once you pass ~100 stars (star-history.com).

## 5. Don'ts

- ❌ No bought stars, star rings, or "star for star" exchanges — GitHub's spam detection removes them and can flag the account.
- ❌ No reposting the same link to 10 subreddits in one hour — space it out and adapt the message.
- ❌ No fake claims in the launch copy (e.g. "HIPAA compliant", "handles thousands of calls") — the audience will check and it will backfire.
- ❌ Don't post in communities you haven't read the rules of.
