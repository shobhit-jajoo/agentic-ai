"""Personalized drafts (initial + one follow-up) with fabrication checks."""

import json
import logging

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.llm import get_llm
from app.models import Company, Contact, ContactStatus, Deliverability, Draft, DraftStatus, EmailSent
from app.prompts import DRAFT_SYSTEM, FOLLOWUP_SYSTEM, EmailDraft
from app.services.portfolio import get_active, profile_corpus
from app.services.suppression import is_suppressed
from app.utils import extract_numbers, extract_urls

log = logging.getLogger(__name__)


def fabrication_warnings(body: str, *, grounding: str, research: dict | None) -> list[str]:
    """Flag numbers and links in the draft that don't appear in the profile or research."""
    warnings = []
    for n in sorted(extract_numbers(body) - extract_numbers(grounding)):
        warnings.append(f"Number '{n}' is not in your resume or the company research - check it's true")
    grounding_lc = grounding.lower()
    for u in extract_urls(body):
        if u.rstrip("/") not in grounding_lc:
            warnings.append(f"Link '{u}' is not in your resume/profile - check it")
    words = len(body.split())
    if words > 150:
        warnings.append(f"Email is {words} words - aim for under 120")
    if research is not None and not research.get("facts"):
        warnings.append("Research found no concrete facts; the hook may be generic")
    return warnings


def _sender_block(profile: dict) -> dict:
    ask = get_settings().outreach_ask.strip()
    return {
        **({"what_the_sender_is_asking_for": ask} if ask else {}),
        "name": profile.get("full_name"),
        "headline": profile.get("headline"),
        "links": profile.get("links", []),
        "skills": profile.get("skills", [])[:20],
        "target_roles": profile.get("target_roles", []),
        "education": profile.get("education", [])[:1],
        "experience": profile.get("experience", []),
    }


def draft_initial(db: Session, contact: Contact) -> Draft | None:
    if db.scalar(select(Draft.id).where(Draft.contact_id == contact.id, Draft.kind == "initial")):
        return None
    if contact.status != ContactStatus.NEW or is_suppressed(db, contact.email):
        return None
    rv = get_active(db)
    co: Company = contact.company
    if rv is None or not co.research:
        return None
    profile, research = rv.profile, co.research
    best = research.get("best_project")
    projects = profile.get("projects", [])
    chosen = next((p for p in projects if p["name"].lower() == (best or "").lower()), projects[0] if projects else None)
    others = [p for p in projects if p is not chosen][:2]

    first_name = contact.first_name or (contact.full_name or "").split(" ")[0] or "there"
    content = f"""<sender>
{json.dumps(_sender_block(profile), indent=1)}
</sender>

<project_to_feature>
{json.dumps(chosen, indent=1)}
</project_to_feature>
<why_this_project>{research.get('project_reason', '')}</why_this_project>

<other_projects_if_more_relevant>
{json.dumps(others, indent=1)}
</other_projects_if_more_relevant>

<company>
Name: {co.name}
Summary: {research.get('summary')}
Product details: {json.dumps(research.get('product_details', []))}
Likely backend challenges: {json.dumps(research.get('engineering_challenges', []))}
Hiring signals: {json.dumps(research.get('hiring_signals', []))}
Facts (the ONLY company facts you may use): {json.dumps([f['claim'] for f in research.get('facts', [])])}
</company>

<recipient>
First name: {first_name}
Title: {contact.title or contact.role}
</recipient>

Write the email to {first_name}."""
    out = get_llm().parse(EmailDraft, system=DRAFT_SYSTEM, content=content, effort="medium", max_tokens=4000)

    grounding = profile_corpus(rv) + json.dumps(research) + " ".join(
        str(x) for x in (co.funding_amount, co.description, get_settings().outreach_ask) if x
    )
    warnings = fabrication_warnings(out.body + " " + out.subject, grounding=grounding, research=research)
    if contact.deliverability == Deliverability.UNVERIFIED:
        warnings.append("Email address is an unverified pattern guess - approving requires 'send anyway'")
    d = Draft(
        contact_id=contact.id, kind="initial", subject=out.subject.strip(), body=out.body.strip(),
        linkedin_note=out.linkedin_note.strip(), project_used=out.project_used, facts_used=out.facts_used,
        warnings=warnings, resume_version_id=rv.id,
    )
    db.add(d)
    db.commit()
    return d


def draft_followup(db: Session, sent: EmailSent) -> Draft | None:
    contact = db.get(Contact, sent.contact_id)
    if contact.status != ContactStatus.SENT or is_suppressed(db, contact.email):
        return None
    if db.scalar(select(Draft.id).where(Draft.contact_id == contact.id, Draft.kind == "followup")):
        return None
    rv = get_active(db)
    if rv is None:
        return None
    original = sent.draft
    content = f"""<original_email subject="{sent.subject}">
{original.body}
</original_email>
<sender>{json.dumps(_sender_block(rv.profile))}</sender>
<projects>{json.dumps([{k: p[k] for k in ('name', 'summary', 'metrics')} for p in rv.profile.get('projects', [])][:4])}</projects>
<project_already_mentioned>{original.project_used}</project_already_mentioned>
Write the follow-up to {contact.first_name or 'them'}."""
    out = get_llm().parse(EmailDraft, system=FOLLOWUP_SYSTEM, content=content, effort="low", max_tokens=2000)
    subject = sent.subject if sent.subject.lower().startswith("re:") else f"Re: {sent.subject}"
    warnings = fabrication_warnings(
        out.body, grounding=profile_corpus(rv) + original.body, research=None
    )
    d = Draft(contact_id=contact.id, kind="followup", subject=subject, body=out.body.strip(),
              project_used=out.project_used, warnings=warnings, resume_version_id=rv.id)
    db.add(d)
    db.commit()
    return d


def regenerate(db: Session, draft: Draft) -> Draft | None:
    if draft.status not in (DraftStatus.PENDING, DraftStatus.SKIPPED):
        raise ValueError("Only pending or skipped drafts can be regenerated")
    contact, kind = draft.contact, draft.kind
    sent = None
    if kind == "followup":
        sent = db.scalar(select(EmailSent).where(EmailSent.contact_id == contact.id, EmailSent.kind == "initial"))
    db.delete(draft)
    db.commit()
    return draft_followup(db, sent) if kind == "followup" else draft_initial(db, contact)


def followup_due(db: Session) -> list[EmailSent]:
    """Initial emails older than N days, no reply, contact still 'sent', no follow-up draft yet."""
    from datetime import datetime, timedelta, timezone

    cutoff = datetime.now(timezone.utc) - timedelta(days=get_settings().followup_after_days)
    rows = db.scalars(
        select(EmailSent).join(Contact, Contact.id == EmailSent.contact_id).where(
            EmailSent.kind == "initial", EmailSent.sent_at <= cutoff, Contact.status == ContactStatus.SENT
        )
    ).all()
    due = []
    for s in rows:
        if s.replies:
            continue
        if db.scalar(select(Draft.id).where(Draft.contact_id == s.contact_id, Draft.kind == "followup")):
            continue
        due.append(s)
    return due
