# Architecture and development plan

## Overview

A single-user system that runs locally. One FastAPI process holds the API, the pipeline,
and the APScheduler jobs. PostgreSQL stores the data. A React (Vite) dashboard is served by
nginx, which proxies `/api` to the backend. All three run in Docker Compose, with ports bound
to `127.0.0.1` only. There is no login, so the dashboard must never be reachable from the network.

```
            ┌──────────────── weekly (Mon 08:00) ────────────────┐
 sources ──▶ discover ─▶ filter ─▶ research ─▶ contacts ─▶ draft ──▶ dashboard review
 (Inc42 RSS, Entrackr RSS,                                            │ approve / edit / skip
  YC directory JSON, manual CSV)                                      ▼
                                       every 2 min: send queue (cap, window, spacing)
                                       every 20 min: reply and bounce poll ─▶ status and suppression
                                       daily: follow-up drafts (5 days, once) ─▶ dashboard review
```

## Data sources (all free)

| Source | How | Notes |
|---|---|---|
| Inc42 | `inc42.com/tag/funding-galore/feed/` (RSS with full text) | Weekly roundup. Claude extracts one row per funded company. |
| Entrackr | `entrackr.com/rss` | Items filtered by funding keywords, then batched into one Claude extraction call. |
| YC | `yc-oss.github.io/api` (a free daily mirror of the YC directory) | Recent batches, plus older companies that are hiring, early-stage, and small. |
| Wellfound | Not automated (its terms of service forbid it) | Manual CSV or URL import in the dashboard. |

Articles are recorded in `source_articles`, so an article is never sent to Claude twice.
Companies are deduplicated by normalized domain, falling back to normalized name.

## Contact discovery (designed around free quotas)

A waterfall, cheapest first. Every paid-quota call is counted in `api_usage` and stops at the monthly limit.

1. **Free:** names of founders and leaders from the research step (the company team/about page,
   the YC company page, founders named in the funding article), plus emails published on the company website.
   Missing websites are found for free by guessing name-based domains; the filter step then confirms the
   site matches the company in the article. LLM web-search grounding is used only if the plan allows it.
2. **Hunter domain search** (free plan: about 25 a month). Returns emails, titles, and the company's email **pattern**.
3. **Pattern construction:** applies Hunter's pattern, or common patterns, to the founder names. Free.
4. **Apollo people match** (optional, free credits). If the free plan refuses the endpoint, the system turns it off and carries on.
5. **Verification:** a free syntax and MX check on everything, then the Hunter verifier
   (free plan: about 50 a month) for the best candidates only.

Deliverability labels: `valid` (verified), `likely` (published on the website, Hunter confidence ≥ 80, or an accept-all
domain), `unverified` (a pattern guess), `invalid` (dropped). You can approve `unverified` drafts only with an
explicit force flag. A bounce suppresses that address automatically.

## Data model

`companies` → `contacts` → `drafts` → `emails_sent` → `replies`, plus:

- `suppressions`: email and/or domain that is never contacted (opt-outs, rejections, bounces)
- `resume_versions`: each uploaded CV, with its raw text and the structured profile Claude extracted; one is active
- `api_usage`: monthly counters for Hunter and Apollo quotas
- `source_articles`: articles already processed

Rules enforced by the database: `UNIQUE(drafts.contact_id, drafts.kind)`, so there is at most one initial email and one
follow-up per contact. `UNIQUE(emails_sent.draft_id)`. `UNIQUE(contacts.email)`.

## Safety rules in the send path

`sending.send_one()` re-checks everything immediately before each send:
the draft was claimed atomically (`UPDATE … WHERE status='approved'`), the contact is not suppressed (by email or
domain) and has the right status, the daily cap is not reached, the time is inside the send window, no one else at the
same company was emailed in the last 3 days, and a follow-up only goes out when the initial email got no reply.

## Location targeting

Only companies based in `TARGET_REGION` (India by default) are kept: discovery drops Inc42/Entrackr rows whose stated
location is elsewhere and keeps only YC companies whose locations or regions are Indian; research rejects any stored
company with a foreign location, and the filter prompt rejects companies whose site shows they are based abroad.
Bengaluru companies are researched first.

## LLM usage

`app/llm.py` has three providers behind one interface: `GeminiLLM` (default, `gemini-3.8-flash` and `gemini-3.5-flash-lite`, JSON-schema
structured output, paced for free-tier rate limits), `OpenAICompatLLM` (Groq, then Cerebras: free keys, fast; `openai/gpt-oss-120b`
and `openai/gpt-oss-20b` on Groq; a model that returns 429/5xx is skipped until its Retry-After ends; PDFs are sent as their
extracted text; no web search) and `AnthropicLLM` (`claude-opus-5-5`). Select one with `LLM_PROVIDER`. With `groq` or
`cerebras`, `ChainLLM` falls back to Gemini when every free model is busy (if a Gemini key is set). Gemini can pool several keys (`GEMINI_API_KEY` plus comma-separated `GEMINI_API_KEYS`, one per Google account): each call uses the least busy key, pacing is per key, a 429 rests that key for that model for `GEMINI_KEY_REST_SECONDS` and tries the next key, and a 5xx moves to the next model.
Every call returns a validated Pydantic object. Anti-fabrication: research returns `facts` with source quotes. Drafts may
use only those facts and your profile. A post-check flags any number or link in a draft that doesn't appear in
the facts or your profile.

## Secrets

`.env` (gitignored) holds API keys. The Gmail OAuth client and token live in `SECRETS_DIR`
(default `~/.outreach-agent`, outside OneDrive and the repo) and are mounted read-only into the container.
Gmail scopes: `gmail.send` and `gmail.readonly` only.

## Phases

1. **Foundation:** uv project, config, models, Alembic migration, tests on SQLite.
2. **Portfolio scanner:** resume upload (PDF, DOCX, TXT) → Claude → structured profile → versioned in the database.
3. **Discovery:** Inc42, Entrackr, and YC sources; extraction; stage and date filter; dedupe.
4. **Filter and research:** website fetch, filter verdict, research facts, best-fit project.
5. **Contacts:** the free-first waterfall above, quota tracking, verification.
6. **Drafting:** personalized initial emails, LinkedIn notes, and fabrication checks.
7. **Gmail:** OAuth CLI, send queue with guards, reply and bounce polling, follow-ups, suppression.
8. **Dashboard:** review queue, companies, tracking, portfolio, suppressions, status and quotas.
9. **Docker Compose:** db, api, and web services; named volumes; localhost-only ports.
