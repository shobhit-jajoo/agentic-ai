"""Filter + research: read each company's website, decide fit, extract facts/people, pick best project."""

import json
import logging

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.llm import LLMError, get_llm
from app.models import Company, CompanyStatus
from app.prompts import (
    FILTER_SYSTEM,
    RESEARCH_SYSTEM,
    WEB_LOOKUP_PROMPT,
    FilterVerdict,
    Research,
)
from app.services.portfolio import get_active
from app.utils import fetch_site, html_to_text, http_client, normalize_domain, normalize_url

log = logging.getLogger(__name__)


def _company_header(co: Company) -> str:
    return (
        f"Company: {co.name}\nSource: {co.source} ({co.source_url})\n"
        f"Funding: {co.funding_stage or '?'} {co.funding_amount or ''} {co.funding_date or ''}\n"
        f"Location: {co.location or '?'}\nDescription from source: {co.description or '-'}\n"
    )


def ensure_website(db: Session, co: Company) -> bool:
    if co.website:
        return True
    try:
        found = get_llm().web_lookup(
            WEB_LOOKUP_PROMPT.format(name=co.name, context=(co.description or "")[:500] + f" ({co.location or ''})")
        )
    except LLMError as e:
        log.warning("web lookup failed for %s: %s", co.name, e)
        return False
    website = found.get("website")
    domain = normalize_domain(website)
    if not domain:
        return False
    if db.scalar(select(Company.id).where(Company.domain == domain, Company.id != co.id)):
        co.status = CompanyStatus.ARCHIVED
        co.error = f"duplicate of existing company with domain {domain}"
        return False
    co.website, co.domain = normalize_url(website), domain
    meta = dict(co.source_meta or {})
    meta["web_people"] = found.get("people") or []
    co.source_meta = meta
    return True


def gather_text(co: Company) -> tuple[str, list[str]]:
    site = fetch_site(co.website)
    parts = [f"=== {p['url']} ===\n{p['text']}" for p in site["pages"]]
    slug = (co.source_meta or {}).get("yc_slug")
    if slug:
        try:
            with http_client() as c:
                r = c.get(f"https://www.ycombinator.com/companies/{slug}")
                if r.status_code == 200:
                    parts.append(f"=== YC directory page ===\n{html_to_text(r.text, 8000)}")
        except httpx.HTTPError:
            pass
    web_people = (co.source_meta or {}).get("web_people")
    if web_people:
        parts.append("=== People found via web search ===\n" + json.dumps(web_people))
    return "\n\n".join(parts)[:45000], site["emails"]


def filter_and_research(db: Session, co: Company) -> None:
    if not ensure_website(db, co):
        if co.status != CompanyStatus.ARCHIVED:
            co.status, co.error = CompanyStatus.ERROR, "website not found"
        db.commit()
        return
    try:
        text, site_emails = gather_text(co)
    except httpx.HTTPError as e:
        co.status, co.error = CompanyStatus.ERROR, f"website fetch failed: {e}"
        db.commit()
        return

    llm = get_llm()
    if co.status != CompanyStatus.QUALIFIED:  # already-qualified companies only need research
        verdict = llm.parse(
            FilterVerdict, system=FILTER_SYSTEM, content=_company_header(co) + "\n" + text[:20000],
            fast=True, effort="low", max_tokens=2000,
        )
        co.filter_fit, co.filter_reason = verdict.fit, verdict.reason
        if not verdict.fit:
            co.status = CompanyStatus.REJECTED
            db.commit()
            return
        co.status = CompanyStatus.QUALIFIED
        db.commit()

    rv = get_active(db)
    if rv is None:
        log.info("No active resume; research for %s will run once one is uploaded", co.name)
        return
    projects = [
        {"name": p["name"], "summary": p["summary"], "stack": p["stack"],
         "metrics": p["metrics"], "backend_relevance": p.get("backend_relevance")}
        for p in rv.profile.get("projects", [])
    ]
    research = llm.parse(
        Research,
        system=RESEARCH_SYSTEM,
        content=(
            _company_header(co)
            + "\n<company_text>\n" + text + "\n</company_text>\n\n"
            + "<candidate_projects>\n" + json.dumps(projects, indent=1) + "\n</candidate_projects>"
        ),
        effort="medium",
        max_tokens=8000,
    )
    data = research.model_dump()
    data["site_emails"] = site_emails
    data["resume_version_id"] = rv.id
    co.research = data
    co.status = CompanyStatus.RESEARCHED
    co.error = None
    db.commit()
