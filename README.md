# Outreach Agent

An AI agent that finds newly funded startups, researches what they build, finds and verifies
founder and CTO emails, and drafts a short personalized email to each, matched to your
most relevant project. **Nothing is sent until you approve it** in a local dashboard.

Runs entirely on your laptop: FastAPI, PostgreSQL, Gemini API (or Claude), Gmail API, React. Docker Compose is optional.

## How it works

| # | Stage | What happens |
|---|-------|--------------|
| 1 | Discover | Weekly (Mon 08:00): Inc42 *Funding Galore* roundups, Entrackr funding news, and the YC directory. Keeps pre-seed to Series A rounds from the last 90 days. Wellfound is imported by hand (CSV). |
| 2 | Filter | The LLM reads each company's website and keeps companies with a real software product likely to need backend engineers. |
| 3 | Research | The LLM summarizes the product and likely stack, lists checkable facts (each with a source quote), names the people, and picks your best-fit project. |
| 4 | Contacts | A free-first waterfall: website and YC page → Hunter domain search → email pattern → Apollo, then MX and Hunter verification, all within free quotas. |
| 5 | Draft | A 4–5 line email using only researched facts and real metrics from your resume, plus a LinkedIn note for you to send yourself. |
| 6 | Review | In the dashboard: approve, edit, regenerate, or skip each draft. Drafts flag any number or link not found in your resume or the research. |
| 7 | Send | Gmail API, from your account. Daily cap (default 25), a weekday send window, and 6–15 minutes between emails. |
| 8 | Follow up | After 5 days with no reply, one follow-up draft in the same thread. It also needs your approval. Then it stops. |
| 9 | Track | Replies and bounces are detected every 20 minutes and classified (interested, interview, rejection, unsubscribe, out of office). Status updates automatically. |

## Built-in rules (enforced in code and in the database)

- Nothing is sent without approval. Editing a draft clears its approval.
- A daily send limit, a send window, spacing between emails, and only one person per company every 3 days.
- At most one follow-up per contact (a database constraint).
- Anyone who replies "no" or asks to stop is added permanently to the do-not-contact list, along with their company's domain. A rejection blocks that company. A bounce blocks that address.
- Addresses that are pattern guesses and unverified need an explicit "send anyway".
- LinkedIn is never automated.
- Secrets stay in `.env` and in a secrets folder outside the repo and OneDrive. Gmail scopes are only `send` and `readonly`.

## Setup

### 1. Prerequisites
- [uv](https://docs.astral.sh/uv/), Node.js 20 or newer, and PostgreSQL (or Docker Desktop, which provides Postgres for you)
- A Gemini API key from [Google AI Studio](https://aistudio.google.com/apikey) (the free tier works).
  Note: on the free tier, Google may use prompts to improve its products. Your resume and the
  public company data are sent to it.
- Faster free alternative: a [Groq API key](https://console.groq.com/keys) (free, no card). Set `LLM_PROVIDER=groq` and `GROQ_API_KEY`; Gemini stays as the fallback.
  Groq's free tier has daily token limits, so busy days fall back to Gemini automatically.
- Optional: free [Hunter](https://hunter.io) and [Apollo](https://www.apollo.io) API keys

### 2. Configure
```bash
cp .env.example .env      # then fill in GEMINI_API_KEY (more keys: GEMINI_API_KEYS=k2,k3), DATABASE_URL, SENDER_NAME, ...
```

### 3. Connect Gmail (one time)
1. In [Google Cloud Console](https://console.cloud.google.com/): create a project, enable the **Gmail API**,
   configure the OAuth consent screen (External, add yourself as a test user), and create an
   **OAuth client ID** of type **Desktop app**.
2. Download its JSON to `<HOST_SECRETS_DIR>/gmail_client_secret.json`.
3. Sign in:
   ```bash
   cd backend
   uv sync
   uv run python -m app.cli gmail-auth     # opens your browser and saves gmail_token.json in the secrets folder
   ```

### 4a. Run without Docker (local PostgreSQL)
Create the database once (psql asks for your `postgres` superuser password):
```bash
psql -U postgres -c "CREATE USER outreach WITH PASSWORD 'pick-a-password';"
psql -U postgres -c "CREATE DATABASE outreach OWNER outreach;"
```
Put the same password in `DATABASE_URL` in `.env`, then:
```bash
cd backend
uv run alembic upgrade head                        # creates the tables
uv run uvicorn app.main:app --port 8000            # terminal 1: API + scheduler
cd frontend && npm install && npm run dev          # terminal 2: dashboard
```
Scheduled jobs (weekly discovery, sending, reply checks) run only while terminal 1 is open.

### 4b. Or run with Docker
```bash
docker compose up -d --build
```
This uses its own Postgres, and needs `HOST_SECRETS_DIR` set in `.env`.

Open **http://127.0.0.1:5173**, upload your resume in **Portfolio**, then click **Status → Run now**.

## Daily use

1. **Review**: read each draft and its research, then edit, approve, or skip it.
2. Approved emails go out automatically within the send window, spaced out.
3. **Tracking**: replies show up with a classification. Set *interview* or *rejected* yourself when needed.
4. Upload a new resume at any time. It becomes the active profile for new drafts, and older versions are kept.

## Free-tier reality

Hunter's free plan allows about 25 domain searches and 50 verifications a month. The pipeline spends
them only on qualified, researched companies, and only where free methods failed. The rest are
labeled *unverified* in the dashboard. Bounces are detected and blocked automatically. Expect roughly
20–40 well-targeted contacts a month on free tiers. You can also add contacts you find yourself on any
company page.

## Development

```bash
cd backend && uv sync && uv run pytest              # tests use SQLite, a fake LLM, and a fake Gmail client
uv run alembic upgrade head && uv run uvicorn app.main:app --reload
cd frontend && npm install && npm run dev           # http://127.0.0.1:5173, proxies /api to :8000
```
CLI: `uv run python -m app.cli run [discover research contacts drafts]`, `followups`, `poll-replies`, `scan-resume FILE`.

See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) for the design.
