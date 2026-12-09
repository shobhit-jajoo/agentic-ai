"""Find and verify decision-maker emails, cheapest source first, within free quotas.

Waterfall: people named in research + emails on the website (free) -> Hunter domain search (quota)
-> pattern construction (free) -> Apollo people/match (optional quota) -> MX check (free)
-> Hunter verifier (quota, best candidates only).
"""

import logging
import re
import time
import unicodedata
from dataclasses import dataclass, field
from functools import lru_cache

import dns.exception
import dns.resolver
import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.models import Company, CompanyStatus, Contact, Deliverability
from app.services import quota
from app.services.suppression import is_suppressed

log = logging.getLogger(__name__)

GENERIC_LOCALPARTS = {
    "info", "hello", "contact", "support", "sales", "admin", "team", "hi", "careers", "jobs",
    "hr", "press", "media", "marketing", "help", "office", "enquiry", "enquiries", "partnerships",
    "privacy", "legal", "billing", "noreply", "no-reply", "founders", "hey", "business",
}
ROLE_PRIORITY = {"cto": 0, "founder": 1, "eng_manager": 2, "other": 3}
COMMON_PATTERNS = ["{first}", "{first}.{last}", "{first}{last}", "{f}{last}"]


@dataclass
class Cand:
    email: str | None
    first: str | None = None
    last: str | None = None
    full_name: str | None = None
    title: str | None = None
    role: str = "other"
    source: str = "pattern"
    deliverability: str = Deliverability.UNVERIFIED
    confidence: int | None = None
    linkedin: str | None = None
    detail: dict = field(default_factory=dict)


def classify_role(title: str | None) -> str:
    t = (title or "").lower()
    if re.search(r"\bcto\b|chief technology|head of engineering|vp,? engineering|vp of engineering|head of tech", t):
        return "cto"
    if re.search(r"founder|\bceo\b|chief executive", t):
        return "founder"
    if re.search(r"engineering manager|engineering lead|tech lead|head of backend|director of engineering", t):
        return "eng_manager"
    return "other"


def _ascii(s: str) -> str:
    return re.sub(r"[^a-z]", "", unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode().lower())


def split_name(full: str) -> tuple[str | None, str | None]:
    parts = [p for p in re.split(r"\s+", full.strip()) if p and not p.endswith(".")]
    if not parts:
        return None, None
    return parts[0], (parts[-1] if len(parts) > 1 else None)


def apply_pattern(pattern: str, first: str | None, last: str | None, domain: str) -> str | None:
    f, l = _ascii(first or ""), _ascii(last or "")
    if not f or ("{last}" in pattern or "{l}" in pattern) and not l:
        return None
    local = (
        pattern.replace("{first}", f).replace("{last}", l).replace("{f}", f[:1]).replace("{l}", l[:1])
    )
    return f"{local}@{domain}"


@lru_cache(maxsize=512)
def has_mx(domain: str) -> bool:
    try:
        return len(dns.resolver.resolve(domain, "MX", lifetime=8)) > 0
    except (dns.exception.DNSException, OSError):
        return False


# ------------------------------------------------------------------ providers


def hunter_domain_search(db: Session, domain: str) -> tuple[list[Cand], str | None]:
    s = get_settings()
    if not s.hunter_api_key or quota.remaining(db, "hunter", "search") <= 0:
        return [], None
    with httpx.Client(timeout=30) as c:
        r = c.get(
            "https://api.hunter.io/v2/domain-search",
            # 1 credit per search however many emails come back (max 10 on the free plan);
            # personal only, so generic inboxes (info@, hr@) don't take up the 10 slots
            params={"domain": domain, "api_key": s.hunter_api_key, "limit": 10, "type": "personal"},
        )
    quota.consume(db, "hunter", "search")
    if r.status_code in (401, 403):
        quota.disable(db, "hunter", "search", f"HTTP {r.status_code}: {r.text[:200]}")
        return [], None
    if r.status_code == 429:
        return [], None
    if r.status_code != 200:
        log.warning("hunter domain-search %s: %s", r.status_code, r.text[:200])
        return [], None
    data = r.json().get("data", {})
    out = []
    for e in data.get("emails", []):
        if e.get("type") == "generic":
            continue
        ver = (e.get("verification") or {}).get("status")
        conf = e.get("confidence") or 0
        deliv = (
            Deliverability.VALID if ver == "valid"
            else Deliverability.INVALID if ver == "invalid"
            else Deliverability.LIKELY if conf >= 80 or ver == "accept_all"
            else Deliverability.UNVERIFIED
        )
        full = " ".join(x for x in (e.get("first_name"), e.get("last_name")) if x) or None
        out.append(Cand(
            email=e["value"].lower(), first=e.get("first_name"), last=e.get("last_name"), full_name=full,
            title=e.get("position"), role=classify_role(e.get("position")), source="hunter",
            deliverability=deliv, confidence=conf, linkedin=e.get("linkedin"),
            detail={"hunter_verification": ver},
        ))
    return out, data.get("pattern")


def hunter_verify(db: Session, email: str) -> str | None:
    """Returns a Deliverability value, or None if we couldn't verify (no key/quota/error)."""
    s = get_settings()
    if not s.hunter_api_key or quota.remaining(db, "hunter", "verify") <= 0:
        return None
    with httpx.Client(timeout=40) as c:
        for attempt in range(2):
            r = c.get("https://api.hunter.io/v2/email-verifier",
                       params={"email": email, "api_key": s.hunter_api_key})
            if r.status_code == 202 and attempt == 0:  # verification still running
                time.sleep(5)
                continue
            break
    quota.consume(db, "hunter", "verify")
    if r.status_code in (401, 403):
        quota.disable(db, "hunter", "verify", f"HTTP {r.status_code}: {r.text[:200]}")
        return None
    if r.status_code != 200:
        return None
    d = r.json().get("data", {})
    status, result = d.get("status"), d.get("result")
    if status == "valid" or result == "deliverable":
        return Deliverability.VALID
    if status in ("invalid", "disposable") or result == "undeliverable":
        return Deliverability.INVALID
    if status == "accept_all":
        return Deliverability.LIKELY
    return Deliverability.UNVERIFIED


def apollo_match(db: Session, first: str, last: str | None, domain: str) -> str | None:
    s = get_settings()
    if not s.apollo_api_key or quota.remaining(db, "apollo", "match") <= 0:
        return None
    with httpx.Client(timeout=30) as c:
        r = c.post(
            "https://api.apollo.io/api/v1/people/match",
            headers={"X-Api-Key": s.apollo_api_key, "Content-Type": "application/json"},
            json={"first_name": first, "last_name": last, "domain": domain, "reveal_personal_emails": False},
        )
    if r.status_code in (401, 403):  # bad key or endpoint not available on the free plan
        quota.disable(db, "apollo", "match", f"HTTP {r.status_code}: {r.text[:200]}")
        return None
    quota.consume(db, "apollo", "match")
    if r.status_code != 200:
        return None
    person = r.json().get("person") or {}
    email = person.get("email")
    if email and "email_not_unlocked" not in email and email.endswith("@" + domain):
        return email.lower()
    return None


# ------------------------------------------------------------------ main


def find_contacts(db: Session, co: Company) -> list[Contact]:
    s = get_settings()
    domain = co.domain
    research = co.research or {}
    if not domain or not has_mx(domain):
        co.status, co.error = CompanyStatus.NO_CONTACTS, "domain has no MX record"
        db.commit()
        return []

    # 1. people named on the site / YC page / web search (free)
    people: dict[str, Cand] = {}
    for p in research.get("people", []) + [
        {"full_name": w.get("full_name"), "title": w.get("title"), "linkedin_url": w.get("linkedin_url")}
        for w in (co.source_meta or {}).get("web_people", []) + (co.source_meta or {}).get("article_people", [])
    ]:
        if not p.get("full_name"):
            continue
        first, last = split_name(p["full_name"])
        key = _ascii(p["full_name"])
        if key and key not in people:
            title = p.get("title")
            role = p.get("role") if p.get("role") in ROLE_PRIORITY else classify_role(title)
            people[key] = Cand(email=None, first=first, last=last, full_name=p["full_name"], title=title,
                               role=role, linkedin=p.get("linkedin_url"))

    # Personal emails published on their own site (free, high confidence)
    for em in research.get("site_emails", []):
        local = em.split("@")[0]
        if local in GENERIC_LOCALPARTS:
            continue
        for p in people.values():
            if p.first and _ascii(p.first) and local.startswith(_ascii(p.first)) and not p.email:
                p.email, p.source, p.deliverability = em, "website", Deliverability.LIKELY

    # 2. Hunter domain search (1 search credit) - only if we still lack emails for leaders
    pattern = None
    leaders_without_email = [p for p in people.values() if not p.email and p.role != "other"]
    hunter_cands: list[Cand] = []
    if leaders_without_email or not people:
        searches_left = quota.remaining(db, "hunter", "search")
        hunter_cands, pattern = hunter_domain_search(db, domain)
        if searches_left > quota.remaining(db, "hunter", "search"):
            mark_hunter_searched(co, len(hunter_cands), pattern)
        for hc in hunter_cands:
            key = _ascii(hc.full_name or "")
            if key and key in people and not people[key].email:
                p = people[key]
                p.email, p.source, p.deliverability, p.confidence = hc.email, "hunter", hc.deliverability, hc.confidence
                p.title = p.title or hc.title
            elif key and key not in people and hc.role != "other":
                people[key] = hc

    # 3. pattern construction / Apollo for leaders still missing an email
    ranked = sorted(people.values(), key=lambda p: ROLE_PRIORITY.get(p.role, 9))
    chosen: list[Cand] = []
    for p in ranked:
        if len(chosen) >= s.max_contacts_per_company:
            break
        if p.role == "other" and chosen:
            break
        if not p.email and p.first:
            if pattern:
                p.email = apply_pattern(pattern, p.first, p.last, domain)
                p.source, p.deliverability = "pattern", Deliverability.UNVERIFIED
                p.detail["pattern"] = pattern
            else:
                apollo_email = apollo_match(db, p.first, p.last, domain)
                if apollo_email:
                    p.email, p.source = apollo_email, "apollo"
                else:
                    _guess_and_verify(db, p, domain)
        if not p.email or p.deliverability == Deliverability.INVALID:
            continue
        # 4. verify the ones we'll actually use (quota-limited)
        if p.deliverability in (Deliverability.UNVERIFIED, Deliverability.LIKELY) and "verified" not in p.detail:
            v = hunter_verify(db, p.email)
            if v:
                p.deliverability, p.detail["verified"] = v, "hunter"
        if p.deliverability == Deliverability.INVALID:
            continue
        if s.require_verified_emails and p.deliverability not in (Deliverability.VALID, Deliverability.LIKELY):
            log.info("skip %s at %s: email could not be verified", p.full_name, domain)
            continue
        chosen.append(p)

    saved = []
    for p in chosen:
        local = p.email.split("@")[0]
        if local in GENERIC_LOCALPARTS or is_suppressed(db, p.email):
            continue
        if db.scalar(select(Contact.id).where(Contact.email == p.email)):
            continue
        c = Contact(
            company_id=co.id, full_name=p.full_name, first_name=p.first, last_name=p.last,
            title=p.title, role=p.role, email=p.email, email_source=p.source,
            deliverability=p.deliverability, verification_detail=p.detail or None,
            confidence=p.confidence, linkedin_url=p.linkedin,
        )
        db.add(c)
        saved.append(c)
    co.status = CompanyStatus.CONTACTS_FOUND if saved else CompanyStatus.NO_CONTACTS
    if not saved:
        co.error = ("no named founder/CTO with a verified email (Hunter credits may be used up; "
                    "add one manually from the dashboard)")
    db.commit()
    return saved


def _guess_and_verify(db: Session, p: Cand, domain: str) -> None:
    """No known pattern: try common patterns. Spend at most 2 verifications; if verification
    is unavailable, keep the most common pattern ({first}@ for small startups) as unverified."""
    tried, rejected = 0, set()
    for pat in COMMON_PATTERNS:
        guess = apply_pattern(pat, p.first, p.last, domain)
        if not guess:
            continue
        if tried >= 2:
            break
        v = hunter_verify(db, guess)
        if v is None:  # can't verify (no key / quota) -> stop spending, fall back below
            break
        tried += 1
        if v in (Deliverability.VALID, Deliverability.LIKELY):
            p.email, p.source, p.deliverability = guess, "pattern", v
            p.detail["verified"] = "hunter"
            return
        rejected.add(guess)
    fallback = apply_pattern(COMMON_PATTERNS[0], p.first, p.last, domain)
    if get_settings().require_verified_emails:
        p.email = None  # no unverified guesses
    elif fallback and fallback not in rejected:
        p.email, p.source, p.deliverability = fallback, "pattern", Deliverability.UNVERIFIED
        p.detail["verified"] = "unavailable"  # don't retry verification in the caller
    else:
        p.email = None


# ------------------------------------------------------------------ Hunter lookup chosen in the dashboard


def mark_hunter_searched(co: Company, found: int, pattern: str | None) -> None:
    from datetime import datetime, timezone

    meta = dict(co.source_meta or {})
    meta["hunter"] = {"searched_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                      "found": found, "pattern": pattern}
    co.source_meta = meta  # reassign so SQLAlchemy sees the JSON change


def _reset_open_drafts(db: Session, c: Contact) -> None:
    from app.models import Draft, DraftStatus

    for d in db.scalars(select(Draft).where(
            Draft.contact_id == c.id,
            Draft.status.in_([DraftStatus.PENDING, DraftStatus.APPROVED, DraftStatus.FAILED]))):
        d.status, d.approved_at, d.force_unverified, d.error = DraftStatus.PENDING, None, False, None


def hunter_lookup_company(db: Session, co: Company) -> dict:
    """One Hunter domain search (1 credit) for a company, merged into its contacts:
    confirm or correct existing emails, and add founders/CTOs Hunter knows about."""
    from app.models import EmailSent

    if not co.domain:
        return {"company_id": co.id, "name": co.name, "result": "no website/domain"}
    if quota.remaining(db, "hunter", "search") <= 0:
        return {"company_id": co.id, "name": co.name, "result": "no Hunter search credits left"}
    cands, pattern = hunter_domain_search(db, co.domain)
    mark_hunter_searched(co, len(cands), pattern)
    by_email = {h.email: h for h in cands}
    by_name = {_ascii(h.full_name): h for h in cands if h.full_name}
    updated = changed = added = 0

    for c in list(co.contacts):
        emailed = db.scalar(select(EmailSent.id).where(EmailSent.contact_id == c.id)) is not None
        h = by_email.get(c.email)
        if h is None and c.full_name and not emailed:
            h = by_name.get(_ascii(c.full_name))
            if h is not None and h.email != c.email and not db.scalar(
                    select(Contact.id).where(Contact.email == h.email, Contact.id != c.id)):
                c.email, c.email_source = h.email, "hunter"
                _reset_open_drafts(db, c)
                changed += 1
            elif h is not None and h.email != c.email:
                h = None
        if h is not None:
            c.deliverability, c.confidence = h.deliverability, h.confidence
            c.title = c.title or h.title
            c.linkedin_url = c.linkedin_url or h.linkedin
            c.verification_detail = {**(c.verification_detail or {}), "verified": "hunter", **h.detail}
            updated += 1
        elif pattern and c.email_source == "pattern" and not emailed and c.first_name:
            fixed = apply_pattern(pattern, c.first_name, c.last_name, co.domain)
            if fixed and fixed != c.email and not db.scalar(select(Contact.id).where(Contact.email == fixed)):
                c.email = fixed  # the company's real format; still unverified
                c.verification_detail = {**(c.verification_detail or {}), "pattern": pattern}
                _reset_open_drafts(db, c)
                changed += 1

    # Add leaders Hunter found that we don't have yet (drafted on the next drafts run)
    s = get_settings()
    have = {c.email for c in co.contacts}
    room = max(0, s.max_contacts_per_company - len(co.contacts))
    for h in sorted(cands, key=lambda h: ROLE_PRIORITY.get(h.role, 9)):
        if room <= 0:
            break
        if (h.role == "other" or h.email in have or h.deliverability not in (Deliverability.VALID, Deliverability.LIKELY)
                or h.email.split("@")[0] in GENERIC_LOCALPARTS or is_suppressed(db, h.email)
                or db.scalar(select(Contact.id).where(Contact.email == h.email))):
            continue
        db.add(Contact(
            company_id=co.id, full_name=h.full_name, first_name=h.first, last_name=h.last, title=h.title,
            role=h.role, email=h.email, email_source="hunter", deliverability=h.deliverability,
            verification_detail=h.detail or None, confidence=h.confidence, linkedin_url=h.linkedin,
        ))
        room -= 1
        added += 1
    if added and co.status == CompanyStatus.NO_CONTACTS:
        co.status, co.error = CompanyStatus.CONTACTS_FOUND, None
    db.commit()
    return {"company_id": co.id, "name": co.name, "result": "ok", "found": len(cands),
            "pattern": pattern, "updated": updated, "changed": changed, "added": added}
