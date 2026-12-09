"""Discover recently funded startups from free sources.

- Inc42 "Funding Galore" weekly roundups (RSS with full article text) -> LLM extraction
- Entrackr RSS funding news -> keyword pre-filter -> batched LLM extraction
- YC directory via the free yc-oss JSON mirror (recent batches + small hiring older companies)
- Manual import (CSV / list) for Wellfound and anything else
"""

import logging
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone

import feedparser
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.llm import LLMError, get_llm
from app.models import Company, SourceArticle
from app.prompts import EXTRACT_SYSTEM, FundingExtraction
from app.services.suppression import domain_suppressed
from app.utils import html_to_text, http_client, normalize_domain, normalize_name, normalize_url

log = logging.getLogger(__name__)

INC42_FEED = "https://inc42.com/tag/funding-galore/feed/"
ENTRACKR_FEED = "https://entrackr.com/rss"
YC_META = "https://yc-oss.github.io/api/meta.json"
YC_HIRING = "https://yc-oss.github.io/api/companies/hiring.json"

FUNDING_WORDS = re.compile(r"\b(raises?|raised|funding|seed|series a|pre-series|secures|bags|backs)\b", re.I)
NOT_STARTUP_ROUND = re.compile(r"\b(ipo|fund\b|launches .* fund|acquire|acquisition|revenue|losses|profit)\b", re.I)


@dataclass
class Candidate:
    name: str
    source: str
    description: str | None = None
    website: str | None = None
    stage: str | None = None
    amount: str | None = None
    funding_date: date | None = None
    investors: list[str] = field(default_factory=list)
    location: str | None = None
    source_url: str | None = None
    meta: dict = field(default_factory=dict)


# ------------------------------------------------------------------ helpers

_STAGE_ALIASES = {
    "pre seed": "pre-seed", "preseed": "pre-seed", "angel": "pre-seed",
    "seed": "seed", "pre-series a": "pre-series a", "pre series a": "pre-series a",
    "pre-series-a": "pre-series a", "series a": "series a", "series-a": "series a",
    "bridge": "bridge",
}


def normalize_stage(stage: str | None) -> str | None:
    if not stage:
        return None
    s = stage.lower().strip().replace("round", "").replace("funding", "").strip()
    for k, v in _STAGE_ALIASES.items():
        if s == k or s.startswith(k):
            return v
    return s


def stage_allowed(stage: str | None) -> bool:
    s = normalize_stage(stage)
    return s is not None and s in get_settings().allowed_stages


def within_lookback(d: date | None) -> bool:
    if d is None:
        return False
    return d >= date.today() - timedelta(days=get_settings().funding_lookback_days)


def _terms_hit(text: str | None, terms: list[str]) -> bool:
    t = (text or "").lower()
    return any(re.search(rf"\b{re.escape(term.lower())}\b", t) for term in terms)


def location_allowed(location: str | None) -> bool | None:
    """True/False when the location says; None when it's unknown. Always True if no target is set."""
    terms = get_settings().target_location_terms
    if not terms:
        return True
    if not (location or "").strip():
        return None
    return _terms_hit(location, terms)


def location_preferred(location: str | None) -> bool:
    return _terms_hit(location, get_settings().preferred_location_terms)


def _parse_date(s: str | None) -> date | None:
    if not s:
        return None
    try:
        return date.fromisoformat(s[:10])
    except ValueError:
        return None


def _entry_date(entry) -> datetime | None:
    t = entry.get("published_parsed") or entry.get("updated_parsed")
    return datetime(*t[:6], tzinfo=timezone.utc) if t else None


def _already_processed(db: Session, url: str) -> bool:
    return db.scalar(select(SourceArticle.id).where(SourceArticle.url == url)) is not None


def _fetch_feed(url: str):
    with http_client() as c:
        r = c.get(url)
        r.raise_for_status()
        return feedparser.parse(r.content)


def _extract(text: str, fallback_url: str | None) -> list[Candidate]:
    result = get_llm().parse(
        FundingExtraction, system=EXTRACT_SYSTEM, content=text, fast=True, effort="low", max_tokens=16000
    )
    out = []
    for fc in result.companies:
        out.append(
            Candidate(
                name=fc.name.strip(),
                source="",
                description=fc.description,
                website=fc.website,
                stage=normalize_stage(fc.stage),
                amount=fc.amount,
                funding_date=_parse_date(fc.announced_date),
                investors=fc.investors,
                location=fc.location,
                source_url=fc.article_url or fallback_url,
                meta={"article_people": [{"full_name": f.full_name, "title": f.title} for f in fc.founders]}
                if fc.founders else {},
            )
        )
    return out


# ------------------------------------------------------------------ sources


def from_inc42(db: Session) -> list[Candidate]:
    feed = _fetch_feed(INC42_FEED)
    cutoff = datetime.now(timezone.utc) - timedelta(days=get_settings().funding_lookback_days)
    found: list[Candidate] = []
    for e in feed.entries:
        url, published = e.get("link"), _entry_date(e)
        if not url or (published and published < cutoff) or _already_processed(db, url):
            continue
        html = (e.get("content") or [{}])[0].get("value") or e.get("summary", "")
        text = f"Article: {e.get('title')}\nPublished: {published:%Y-%m-%d}\nURL: {url}\n\n{html_to_text(html, 40000)}"
        try:
            cands = _extract(text, url)
        except LLMError as err:
            log.warning("inc42 extraction failed for %s: %s", url, err)
            continue
        for c in cands:
            c.source = "inc42"
            c.funding_date = c.funding_date or (published.date() if published else None)
        found += cands
        db.add(SourceArticle(source="inc42", url=url, title=e.get("title"), published_at=published,
                             companies_found=len(cands)))
        db.commit()
    return found


def from_entrackr(db: Session) -> list[Candidate]:
    feed = _fetch_feed(ENTRACKR_FEED)
    cutoff = datetime.now(timezone.utc) - timedelta(days=get_settings().funding_lookback_days)
    items = []
    for e in feed.entries:
        url, title, published = e.get("link"), e.get("title", ""), _entry_date(e)
        if not url or (published and published < cutoff) or _already_processed(db, url):
            continue
        if not FUNDING_WORDS.search(title) or NOT_STARTUP_ROUND.search(title):
            # Record non-funding items so we don't re-check them every week.
            db.add(SourceArticle(source="entrackr", url=url, title=title, published_at=published))
            continue
        summary = html_to_text(e.get("summary", ""), 1500)
        items.append((url, title, published, summary))
    db.commit()
    found: list[Candidate] = []
    for i in range(0, len(items), 15):  # batch to save tokens
        batch = items[i : i + 15]
        text = "\n\n---\n\n".join(
            f"URL: {u}\nPublished: {p:%Y-%m-%d}\nTitle: {t}\n{s}" if p else f"URL: {u}\nTitle: {t}\n{s}"
            for u, t, p, s in batch
        )
        try:
            cands = _extract(text, None)
        except LLMError as err:
            log.warning("entrackr extraction failed: %s", err)
            continue
        for c in cands:
            c.source = "entrackr"
        found += cands
        for u, t, p, _ in batch:
            db.add(SourceArticle(source="entrackr", url=u, title=t, published_at=p,
                                 companies_found=sum(1 for c in cands if c.source_url == u)))
        db.commit()
    return found


def _yc_recent_batch_urls(meta: dict, n: int) -> list[str]:
    # meta["batches"] is ordered newest first; skip future batches with very few companies
    out = []
    for _slug, b in meta.get("batches", {}).items():
        if b.get("count", 0) < 5:
            continue
        out.append(b["api"])
        if len(out) >= n:
            break
    return out


def from_yc(db: Session) -> list[Candidate]:
    s = get_settings()
    found: list[Candidate] = []
    seen: set[str] = set()
    with http_client(timeout=60) as c:
        meta = c.get(YC_META).json()
        recent = []
        for url in _yc_recent_batch_urls(meta, s.yc_recent_batches):
            recent += c.get(url).json()
        older = c.get(YC_HIRING).json()

    def where(co: dict) -> str:
        return "; ".join([co.get("all_locations") or "", *(co.get("regions") or [])])

    def ok(co: dict) -> bool:
        return (
            location_allowed(where(co)) is True
            and co.get("status") == "Active"
            and co.get("website")
            and "Hardware" not in (co.get("tags") or [])
            and co.get("industry") not in ("Industrials", "Real Estate and Construction")
        )

    # Recent batches first (newest money), then older small hiring startups.
    pool = [x for x in recent if ok(x)]
    pool += [
        x for x in older
        if ok(x) and x.get("stage") == "Early" and (x.get("team_size") or 999) <= s.yc_older_max_team_size
    ]
    pool.sort(key=lambda co: not location_preferred(where(co)))  # stable: keeps recent-first within each group
    for co in pool:
        key = normalize_domain(co.get("website"))
        if not key or key in seen:
            continue
        seen.add(key)
        if _exists(db, co["name"], key):
            continue
        found.append(
            Candidate(
                name=co["name"],
                source="yc",
                description=co.get("long_description") or co.get("one_liner"),
                website=co.get("website"),
                stage="seed",  # YC companies are seed-stage by definition of the program
                funding_date=None,
                location=co.get("all_locations"),
                source_url=co.get("url"),
                meta={"batch": co.get("batch"), "team_size": co.get("team_size"),
                      "isHiring": co.get("isHiring"), "regions": co.get("regions"),
                      "industries": co.get("industries"), "yc_slug": co.get("slug")},
            )
        )
        if len(found) >= s.yc_max_companies_per_run:
            break
    return found


def from_manual(rows: list[dict]) -> list[Candidate]:
    """rows: dicts with name, website, and optional description/stage/amount/date/source_url."""
    out = []
    for r in rows:
        if not r.get("name"):
            continue
        out.append(
            Candidate(
                name=r["name"].strip(),
                source=r.get("source") or "manual",
                description=r.get("description"),
                website=r.get("website"),
                stage=normalize_stage(r.get("stage")),
                amount=r.get("amount"),
                funding_date=_parse_date(r.get("date")),
                source_url=r.get("source_url"),
                meta={"manual": True},
            )
        )
    return out


# ------------------------------------------------------------------ persistence


def _exists(db: Session, name: str, domain: str | None) -> bool:
    q = select(Company.id).where(Company.normalized_name == normalize_name(name))
    if db.scalar(q) is not None:
        return True
    return domain is not None and db.scalar(select(Company.id).where(Company.domain == domain)) is not None


def save_candidates(db: Session, cands: list[Candidate], *, require_funding_filter: bool = True) -> list[Company]:
    """Apply stage/date rules and dedupe, then insert. YC and manual rows skip the date rule."""
    saved = []
    for c in cands:
        domain = normalize_domain(c.website)
        if c.source in ("inc42", "entrackr") and require_funding_filter:
            if not stage_allowed(c.stage) or not within_lookback(c.funding_date):
                log.info("skip %s: stage=%s date=%s", c.name, c.stage, c.funding_date)
                continue
        if c.source != "manual" and location_allowed(c.location) is False:
            log.info("skip %s: location %r is outside %s", c.name, c.location, get_settings().target_region)
            continue
        if _exists(db, c.name, domain) or domain_suppressed(db, domain):
            continue
        co = Company(
            name=c.name,
            normalized_name=normalize_name(c.name),
            domain=domain,
            website=normalize_url(c.website),
            description=c.description,
            location=c.location,
            source=c.source,
            source_url=c.source_url,
            source_meta=c.meta or None,
            funding_stage=c.stage,
            funding_amount=c.amount,
            funding_date=c.funding_date,
            investors=", ".join(c.investors) if c.investors else None,
        )
        db.add(co)
        db.flush()
        saved.append(co)
    db.commit()
    return saved


def discover(db: Session, sources: tuple[str, ...] = ("inc42", "entrackr", "yc")) -> dict:
    report = {}
    fns = {"inc42": from_inc42, "entrackr": from_entrackr, "yc": from_yc}
    for name in sources:
        try:
            cands = fns[name](db)
            saved = save_candidates(db, cands)
            report[name] = {"candidates": len(cands), "saved": len(saved)}
        except Exception as e:  # one broken source must not stop the others
            db.rollback()
            log.exception("source %s failed", name)
            report[name] = {"error": str(e)}
    return report
