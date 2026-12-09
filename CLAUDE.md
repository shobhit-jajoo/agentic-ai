# CLAUDE.md

Guidance for Claude Code when working in this repository.

## What this is

A personal, single-user job-outreach agent that runs **locally only**. It discovers newly funded
startups, filters and researches them with an LLM (Gemini by default), finds and verifies decision-maker emails within free
API quotas, drafts personalized emails from the user's own resume, and sends through the user's
personal Gmail **only after per-draft approval** in a React dashboard. Design: [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

## Layout

- `backend/app/`: FastAPI app. `api.py` (routes), `models.py` (schema), `prompts.py` (all LLM
  prompts and Pydantic output schemas), `llm.py` (Gemini and Anthropic providers behind one interface), `gmail.py`, `pipeline.py`, `scheduler.py`, `cli.py`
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
  `$ref`s inlined, client-side pacing via `GEMINI_MIN_INTERVAL_SECONDS` for free-tier RPM, and backoff on
  429/5xx; models `gemini-3.8-flash` (research, drafting) and `gemini-3.5-flash-lite` (extraction, filter, classification)) or `anthropic` (`AnthropicLLM`, `claude-opus-5-5`). `effort` applies only
  to Anthropic.
- Pipeline stages are idempotent and resumable: companies move through statuses
  `new → qualified/rejected → researched → contacts_found/no_contacts`, and articles are recorded in `source_articles`.
- Stored datetimes are UTC. Use `sending.as_utc()` before comparing values read from SQLite.
- APScheduler runs inside the API process, so use one uvicorn worker only.

## Decisions (from the user)

- Sources: Inc42 and Entrackr via RSS plus Claude extraction; YC via the free yc-oss JSON (recent batches plus
  small, hiring, early-stage older companies); Wellfound manual only. Targets Indian and global startups.
- Free tiers only (Hunter, Apollo, free methods). Personal Gmail. Everything local; no cloud deployment.
- LLM: Gemini API (the user's choice, free tier), with Claude kept as an option. Database: the user's local PostgreSQL; Docker is optional.
- The portfolio scanner stores every resume upload as a version (`resume_versions`); the active one drives drafts.
- 6th table `suppressions` added. Supporting tables: `resume_versions`, `api_usage`, `source_articles`.
- Stack: Python, FastAPI, SQLAlchemy, Alembic, uv, React and Vite, Postgres with Docker named volumes.
- Gemini free key (tested 2026-12-09): `gemini-3.8-flash`, `3.7-flash`, `3.5-flash` and `3.5-flash-lite` work; 2.5 models
  are closed to new users; `gemini-flash-latest` does not exist. Google Search grounding returns 429 (not on the free
  plan), so `web_lookup` turns itself off for the session and the pipeline uses free website guessing
  (`research.guess_website`) plus founders extracted from articles (`source_meta.article_people`).
  Gemini models often return 503 (high demand). On 429 or 5xx, `_generate` switches at once to the next model in
  `GEMINI_FALLBACK_MODELS` (each has its own free quota) and backs off only after all of them fail.
- Remote: https://github.com/shobhit-jajoo/agentic-ai
