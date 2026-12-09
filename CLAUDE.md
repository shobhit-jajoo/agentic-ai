# CLAUDE.md

Guidance for Claude Code when working in this repository.

## What this is

A personal, single-user job-outreach agent that runs **locally only**. It discovers newly funded
startups, filters and researches them with Claude, finds and verifies decision-maker emails within free
API quotas, drafts personalized emails from the user's own resume, and sends through the user's
personal Gmail **only after per-draft approval** in a React dashboard. Design: [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

## Layout

- `backend/app/`: FastAPI app. `api.py` (routes), `models.py` (schema), `prompts.py` (all Claude
  prompts and Pydantic output schemas), `llm.py` (SDK wrapper), `gmail.py`, `pipeline.py`, `scheduler.py`, `cli.py`
- `backend/app/services/`: `discovery`, `research`, `contacts`, `drafting`, `sending`, `replies`,
  `portfolio`, `suppression`, `quota`
- `backend/alembic/`: migrations. `frontend/src/views/`: dashboard tabs. `docker-compose.yml`: db, api, web.

## Commands

- Tests: `cd backend && uv run pytest` (SQLite in memory, `FakeLLM` and `FakeGmail` in `tests/conftest.py`)
- New migration: `DATABASE_URL=sqlite:///gen.db uv run alembic revision --autogenerate -m "..."`, then delete gen.db
- Frontend type-check and build: `cd frontend && npm run build`
- Full stack: `docker compose up -d --build` → http://127.0.0.1:5173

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

- Claude calls go through `LLM.parse(schema, …)` (structured outputs plus server-side refusal fallbacks).
  The default model is `claude-opus-5-5` (`CLAUDE_MODEL`, `CLAUDE_MODEL_FAST`). Use `effort="low"` for
  extraction, filtering, and classification, and `medium` for research and drafting.
- Pipeline stages are idempotent and resumable: companies move through statuses
  `new → qualified/rejected → researched → contacts_found/no_contacts`, and articles are recorded in `source_articles`.
- Stored datetimes are UTC. Use `sending.as_utc()` before comparing values read from SQLite.
- APScheduler runs inside the API process, so use one uvicorn worker only.

## Decisions (from the user)

- Sources: Inc42 and Entrackr via RSS plus Claude extraction; YC via the free yc-oss JSON (recent batches plus
  small, hiring, early-stage older companies); Wellfound manual only. Targets Indian and global startups.
- Free tiers only (Hunter, Apollo, free methods). Personal Gmail. Everything local; no cloud deployment.
- The portfolio scanner stores every resume upload as a version (`resume_versions`); the active one drives drafts.
- 6th table `suppressions` added. Supporting tables: `resume_versions`, `api_usage`, `source_articles`.
- Stack: Python, FastAPI, SQLAlchemy, Alembic, uv, React and Vite, Postgres with Docker named volumes.
- Remote: https://github.com/shobhit-jajoo/agentic-ai
