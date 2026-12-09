# CLAUDE.md

Guidance for Claude Code when working in this repository.

## What this is

A personal, single-user job-outreach agent that runs **locally only**. It discovers newly funded
startups, filters and researches them with an LLM (Gemini by default), finds and verifies decision-maker emails within free
API quotas, drafts personalized emails from the user's own resume, and sends through the user's
personal Gmail **only after per-draft approval** in a React dashboard. Design: [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

## Layout

- `backend/app/`: FastAPI app. `api.py` (routes), `models.py` (schema), `prompts.py` (all LLM
  prompts and Pydantic output schemas), `llm.py` (Gemini, Groq/Cerebras and Anthropic providers behind one interface), `gmail.py`, `pipeline.py`, `scheduler.py`, `cli.py`
- `backend/app/services/`: `discovery`, `research`, `contacts`, `drafting`, `sending`, `replies`,
  `portfolio`, `suppression`, `quota`
- `backend/alembic/`: migrations. `frontend/src/views/`: dashboard tabs. `docker-compose.yml`: db, api, web.

## Commands

- Tests: `cd backend && uv run pytest` (SQLite in memory, `FakeLLM` and `FakeGmail` in `tests/conftest.py`)
- New migration: `DATABASE_URL=sqlite:///gen.db uv run alembic revision --autogenerate -m "..."`, then delete gen.db
- Frontend type-check and build: `cd frontend && npm run build`
- Native run: local PostgreSQL 18 (Windows service, port 5432), `uv run alembic upgrade head`,
  `uv run uvicorn app.main:app --port 8000`, and `npm run dev` in frontend/ → http://127.0.0.1:5173
- Docker alternative: `docker compose up -d --build`

## Hard rules (enforced in code, keep them that way)

- **Never send without approval.** `sending.send_draft` claims a draft atomically
  (`UPDATE … WHERE status='approved'`) and `check_sendable` re-checks every guard before each send.
  Editing a draft resets it to `pending_review`.
- **Daily cap, send window, spacing, a 3-day cooldown per company**, all in `sending.py`.
- **At most one follow-up per contact:** `UNIQUE(drafts.contact_id, kind)`. A follow-up goes out only if the
  initial email is at least 5 days old and has no replies.
- **Do-not-contact is permanent:** a "no" or "stop" reply suppresses the email and the domain; a rejection
  suppresses the domain; a bounce suppresses the email. Discovery, contacts, drafting, approval, and sending
  all check `suppressions`. The API refuses to delete `unsubscribe` and `rejection` rows.
- **No fabrication:** drafts may use only research `facts` (each with a source quote) and the active resume
  profile. `drafting.fabrication_warnings` flags any number or link that isn't grounded in them. Never weaken this.
- **No LinkedIn automation**: only `linkedin_note` text, which the user sends by hand.
- **Free tiers only:** every Hunter and Apollo call goes through `quota.remaining/consume`. Nothing may require
  a paid subscription. Wellfound is never scraped (manual CSV import only).
- **Secrets:** API keys in `.env` (gitignored). The Gmail client and token live in `SECRETS_DIR`
  (`~/.outreach-agent` on the host, mounted read-only at `/secrets`). Never commit them, and never log tokens or keys.
- **Local only:** compose ports bind to `127.0.0.1`; there is no auth, so never expose them.

## Conventions

- All LLM calls go through `get_llm().parse(schema, system=, content=, pdf=)` and `.web_lookup()`. Never call a
  provider SDK elsewhere. `LLM_PROVIDER=gemini` (default; `GeminiLLM`: JSON-schema structured output with
  `$ref`s inlined, a key pool (`GEMINI_API_KEY` + comma-separated `GEMINI_API_KEYS`, least busy key first, a key resting after 429), client-side pacing per key via `GEMINI_MIN_INTERVAL_SECONDS` for free-tier RPM, and backoff on
  429/5xx; models `gemini-3.8-flash` (research, drafting) and `gemini-3.5-flash-lite` (extraction, filter, classification)) `groq`/`cerebras` (`OpenAICompatLLM` over httpx: Groq then Cerebras, per-model
  cooldown on 429/5xx, PDFs sent as extracted text, `web_lookup` returns `{}`; wrapped in `ChainLLM` with Gemini last), or `anthropic`
  (`AnthropicLLM`, `claude-opus-5-5`). `effort` applies to Anthropic and to gpt-oss models (`reasoning_effort`).
- Pipeline stages are idempotent and resumable: companies move through statuses
  `new → qualified/rejected → researched → contacts_found/no_contacts`, and articles are recorded in `source_articles`.
- Stored datetimes are UTC. Use `sending.as_utc()` before comparing values read from SQLite.
- APScheduler runs inside the API process, so use one uvicorn worker only.

## Decisions (from the user)

- Sources: Inc42 and Entrackr via RSS plus Claude extraction; YC via the free yc-oss JSON (recent batches plus
  small, hiring, early-stage older companies); Wellfound manual only. Targets startups based in India only
  (`target_location_terms`; Bengaluru first via `preferred_location_terms`), changed 2026-12-09; YC keeps only India-located
  companies. Emails ask for `OUTREACH_ASK` (e.g. a summer internship), which counts as grounded text.
- Free tiers only (Hunter, Apollo, free methods). Personal Gmail. Everything local; no cloud deployment.
- LLM: Gemini API (the user's choice, free tier), with Claude kept as an option. Groq/Cerebras added 2026-12-09 because
  free Gemini was slow (constant 503s, ~60 s replies). Database: the user's local PostgreSQL; Docker is optional.
- The portfolio scanner stores every resume upload as a version (`resume_versions`); the active one drives drafts.
- 6th table `suppressions` added. Supporting tables: `resume_versions`, `api_usage`, `source_articles`.
- Stack: Python, FastAPI, SQLAlchemy, Alembic, uv, React and Vite, Postgres with Docker named volumes.
- Gemini free key (tested 2026-12-09): `gemini-3.8-flash`, `3.7-flash`, `3.5-flash` and `3.5-flash-lite` work; 2.5 models
  are closed to new users; `gemini-flash-latest` does not exist. Google Search grounding returns 429 (not on the free
  plan), so `web_lookup` turns itself off for the session and the pipeline uses free website guessing
  (`research.guess_website`) plus founders extracted from articles (`source_meta.article_people`).
  Gemini models often return 503 (high demand). On 429 or 5xx, `_generate` switches at once to the next model in
  `GEMINI_FALLBACK_MODELS` (each has its own free quota) and backs off only after all of them fail.
- Archived companies can be deleted (one, or all via `POST /companies/delete-archived`) with their contacts and drafts;
  companies with sent emails are always kept. Several Gemini keys from different accounts are pooled (2026-12-09).
- No unverified email guesses (`REQUIRE_VERIFIED_EMAILS=true`, 2026-12-10): contacts keep only Hunter-verified
  or near-certain (own-site, Hunter confidence >= 80, catch-all) emails; otherwise the company is `no_contacts`. No Apollo key.
- Every email carries the resume file as an attachment (`ATTACH_RESUME=true`; `resume_versions.file_data`); sending
  refuses if no file is stored. The recipient can be changed in Review before the first send (re-verified, needs re-approval).
- Hunter credits (measured 2026-12-10, free plan, 50 credits/month): a domain search costs 1 credit however many
  emails it returns (bulk upload is no cheaper), a verification costs 0.5. Companies tab: select companies and
  look them up with Hunter (`POST /companies/hunter-lookup`); `source_meta.hunter` marks searched ones.
  Review lists verified addresses first.
- Emails go out as plain text plus an HTML version where a line of only links (portfolio, LinkedIn, GitHub) shows as
  small buttons (`EMAIL_LINK_BUTTONS`, `services/email_html.py`). `start-agent.bat` starts the backend at login.
- Remote: https://github.com/shobhit-jajoo/agentic-ai
