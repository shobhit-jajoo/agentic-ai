"""REST API for the dashboard. Local-only, no auth (ports are bound to 127.0.0.1)."""

import csv
import io
import threading
from datetime import timezone

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
from pydantic import BaseModel
from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from app import pipeline, scheduler
from app.config import get_settings
from app.db import get_db
from app.gmail import gmail_status
from app.llm import LLMError
from app.models import (
    Company,
    CompanyStatus,
    Contact,
    ContactStatus,
    Deliverability,
    Draft,
    DraftStatus,
    EmailSent,
    Reply,
    ResumeVersion,
    Suppression,
    utcnow,
)
from app.services import discovery, drafting, portfolio, quota
from app.services.sending import in_send_window, sent_today
from app.services.suppression import is_suppressed, suppress
from app.utils import email_domain, normalize_domain, normalize_url

router = APIRouter(prefix="/api")


def _dt(v):
    if v is None:
        return None
    return (v.replace(tzinfo=timezone.utc) if getattr(v, "tzinfo", 1) is None else v).isoformat()


def company_out(c: Company, full: bool = False) -> dict:
    d = {
        "id": c.id, "name": c.name, "domain": c.domain, "website": c.website, "source": c.source,
        "source_url": c.source_url, "funding_stage": c.funding_stage, "funding_amount": c.funding_amount,
        "funding_date": c.funding_date.isoformat() if c.funding_date else None, "location": c.location,
        "status": c.status, "filter_reason": c.filter_reason, "error": c.error,
        "description": c.description, "created_at": _dt(c.created_at),
        "summary": (c.research or {}).get("summary"),
        "hunter": (c.source_meta or {}).get("hunter"),
    }
    if full:
        d["research"] = c.research
        d["investors"] = c.investors
        d["source_meta"] = c.source_meta
        d["contacts"] = [contact_out(x) for x in c.contacts]
    return d


def contact_out(c: Contact) -> dict:
    return {
        "id": c.id, "company_id": c.company_id, "company_name": c.company.name if c.company else None,
        "full_name": c.full_name, "first_name": c.first_name, "title": c.title, "role": c.role,
        "email": c.email, "email_source": c.email_source, "deliverability": c.deliverability,
        "confidence": c.confidence, "linkedin_url": c.linkedin_url, "status": c.status, "notes": c.notes,
    }


UNVERIFIED_WARNING = "Email address is unverified - approving requires 'send anyway' (or click Verify)"


def draft_out(d: Draft) -> dict:
    c = d.contact
    # The address warning reflects the contact now (it may have been verified since the draft was written)
    warnings = [w for w in (d.warnings or []) if not w.startswith("Email address is an unverified")]
    if c.deliverability == Deliverability.UNVERIFIED:
        warnings.append(UNVERIFIED_WARNING)
    return {
        "id": d.id, "kind": d.kind, "subject": d.subject, "body": d.body, "linkedin_note": d.linkedin_note,
        "project_used": d.project_used, "facts_used": d.facts_used, "warnings": warnings,
        "status": d.status, "edited": d.edited, "force_unverified": d.force_unverified, "error": d.error,
        "created_at": _dt(d.created_at), "approved_at": _dt(d.approved_at),
        "contact": contact_out(c), "company": company_out(c.company, full=False),
        "research": c.company.research,
        "attachment": _attachment_name(d),
    }


def _attachment_name(d: Draft) -> str | None:
    from sqlalchemy.orm import object_session

    from app.services.sending import resume_attachment

    if not get_settings().attach_resume:
        return None
    rv = resume_attachment(object_session(d), d)
    return rv.filename if rv else None


# ------------------------------------------------------------------ status


@router.get("/health")
def health():
    return {"ok": True}


@router.get("/stats")
def stats(db: Session = Depends(get_db)):
    s = get_settings()

    def count(model, col, val):
        return db.scalar(select(func.count(model.id)).where(col == val)) or 0

    total_sent = db.scalar(select(func.count(EmailSent.id))) or 0
    replied = db.scalar(
        select(func.count(Contact.id)).where(
            Contact.status.in_([ContactStatus.REPLIED, ContactStatus.INTERVIEW, ContactStatus.REJECTED])
        )
    ) or 0
    contacted = db.scalar(select(func.count(func.distinct(EmailSent.contact_id)))) or 0
    return {
        "companies": db.scalar(select(func.count(Company.id))) or 0,
        "companies_by_status": dict(db.execute(select(Company.status, func.count(Company.id)).group_by(Company.status)).all()),
        "contacts_by_status": dict(db.execute(select(Contact.status, func.count(Contact.id)).group_by(Contact.status)).all()),
        "drafts_pending": count(Draft, Draft.status, DraftStatus.PENDING),
        "drafts_approved": count(Draft, Draft.status, DraftStatus.APPROVED),
        "emails_sent": total_sent,
        "companies_reached": db.scalar(
            select(func.count(func.distinct(Contact.company_id))).join(EmailSent, EmailSent.contact_id == Contact.id)
        ) or 0,
        "reply_rate": round(100 * replied / contacted, 1) if contacted else None,
        "sent_today": sent_today(db),
        "daily_limit": s.daily_send_limit,
        "in_send_window": in_send_window(),
        "quotas": quota.usage_report(db),
        "pipeline": pipeline.state,
        "jobs": scheduler.jobs(),
        "has_active_resume": portfolio.get_active(db) is not None,
    }


@router.get("/gmail/status")
def gmail():
    return gmail_status()


# ------------------------------------------------------------------ pipeline


class RunRequest(BaseModel):
    stages: list[str] = list(pipeline.ALL_STAGES)
    sources: list[str] = ["inc42", "entrackr", "yc"]


@router.post("/pipeline/run")
def run(req: RunRequest):
    if pipeline.state["running"]:
        raise HTTPException(409, "Pipeline already running")
    bad = set(req.stages) - set(pipeline.ALL_STAGES)
    if bad:
        raise HTTPException(400, f"Unknown stages: {bad}")
    threading.Thread(target=pipeline.run_pipeline, args=(tuple(req.stages), tuple(req.sources)), daemon=True).start()
    return {"started": True}


@router.post("/pipeline/followups")
def followups():
    return pipeline.run_followups()


@router.get("/pipeline/status")
def pipeline_status():
    return pipeline.state


# ------------------------------------------------------------------ companies


@router.get("/companies")
def list_companies(status: str | None = None, limit: int = 300, db: Session = Depends(get_db)):
    q = select(Company).order_by(Company.created_at.desc()).limit(limit)
    if status:
        q = q.where(Company.status == status)
    return [company_out(c) for c in db.scalars(q)]


class HunterLookup(BaseModel):
    ids: list[int]


@router.post("/companies/hunter-lookup")
def hunter_lookup(body: HunterLookup, db: Session = Depends(get_db)):
    """One Hunter domain search (1 credit) per selected company."""
    from app.services.contacts import hunter_lookup_company

    if not get_settings().hunter_api_key:
        raise HTTPException(400, "HUNTER_API_KEY is not set in .env (restart the backend after adding it)")
    results = []
    for cid in dict.fromkeys(body.ids):
        co = db.get(Company, cid)
        if co:
            results.append(hunter_lookup_company(db, co))
    return {"results": results, "searches_left": quota.remaining(db, "hunter", "search")}


@router.get("/companies/{cid}")
def get_company(cid: int, db: Session = Depends(get_db)):
    c = db.get(Company, cid)
    if not c:
        raise HTTPException(404)
    return company_out(c, full=True)


class CompanyPatch(BaseModel):
    status: str | None = None
    website: str | None = None


@router.patch("/companies/{cid}")
def patch_company(cid: int, body: CompanyPatch, db: Session = Depends(get_db)):
    c = db.get(Company, cid)
    if not c:
        raise HTTPException(404)
    if body.website:
        c.website, c.domain = normalize_url(body.website), normalize_domain(body.website)
        if c.status == CompanyStatus.ERROR:
            c.status, c.error = CompanyStatus.NEW, None
    if body.status:
        if body.status not in (CompanyStatus.ARCHIVED, CompanyStatus.NEW, CompanyStatus.QUALIFIED):
            raise HTTPException(400, "status can be set to archived, new (re-process) or qualified (override filter)")
        c.status = body.status
    db.commit()
    return company_out(c)


def _delete_archived(db: Session, ids: list[int]) -> dict:
    """Delete archived companies with their contacts and drafts. Companies we already emailed are kept:
    their sent emails drive the company cooldown, follow-ups and reply tracking."""
    emailed = set(db.scalars(select(Contact.company_id).join(EmailSent, EmailSent.contact_id == Contact.id)))
    doomed = [i for i in ids if i not in emailed]
    if doomed:
        contact_ids = select(Contact.id).where(Contact.company_id.in_(doomed))
        db.execute(delete(Draft).where(Draft.contact_id.in_(contact_ids)))
        db.execute(delete(Contact).where(Contact.company_id.in_(doomed)))
        db.execute(delete(Company).where(Company.id.in_(doomed)))
    db.commit()
    return {"deleted": len(doomed), "kept_emailed": len(ids) - len(doomed)}


@router.delete("/companies/{cid}")
def delete_company(cid: int, db: Session = Depends(get_db)):
    c = db.get(Company, cid)
    if not c:
        raise HTTPException(404)
    if c.status != CompanyStatus.ARCHIVED:
        raise HTTPException(400, "archive the company before deleting it")
    r = _delete_archived(db, [cid])
    if not r["deleted"]:
        raise HTTPException(400, "this company was already emailed, so it is kept (sending history)")
    return r


@router.post("/companies/delete-archived")
def delete_archived_companies(db: Session = Depends(get_db)):
    ids = list(db.scalars(select(Company.id).where(Company.status == CompanyStatus.ARCHIVED)))
    return _delete_archived(db, ids)


class ImportRequest(BaseModel):
    csv_text: str  # header: name,website,description,stage,amount,date,source_url


@router.post("/companies/import")
def import_companies(req: ImportRequest, db: Session = Depends(get_db)):
    """Manual import, e.g. companies you found on Wellfound."""
    rows = list(csv.DictReader(io.StringIO(req.csv_text.strip())))
    if not rows or "name" not in rows[0]:
        raise HTTPException(400, "CSV needs a header row with at least: name,website")
    saved = discovery.save_candidates(db, discovery.from_manual(rows), require_funding_filter=False)
    return {"rows": len(rows), "saved": len(saved)}


# ------------------------------------------------------------------ contacts


@router.get("/contacts")
def list_contacts(status: str | None = None, db: Session = Depends(get_db)):
    q = select(Contact).order_by(Contact.updated_at.desc())
    if status:
        q = q.where(Contact.status == status)
    return [contact_out(c) for c in db.scalars(q)]


class ContactCreate(BaseModel):
    company_id: int
    full_name: str
    email: str
    title: str | None = None


@router.post("/contacts")
def add_contact(body: ContactCreate, db: Session = Depends(get_db)):
    """Add a contact you found yourself; it gets drafted on the next drafts run."""
    email = body.email.strip().lower()
    if is_suppressed(db, email):
        raise HTTPException(400, "This email or domain is on the suppression list")
    if db.scalar(select(Contact.id).where(Contact.email == email)):
        raise HTTPException(409, "Contact already exists")
    from app.services.contacts import classify_role, split_name

    first, last = split_name(body.full_name)
    c = Contact(company_id=body.company_id, full_name=body.full_name, first_name=first, last_name=last,
                title=body.title, role=classify_role(body.title), email=email, email_source="manual",
                deliverability=Deliverability.LIKELY)
    db.add(c)
    co = db.get(Company, body.company_id)
    if co and co.status == CompanyStatus.NO_CONTACTS:
        co.status = CompanyStatus.CONTACTS_FOUND
    db.commit()
    return contact_out(c)


class ContactPatch(BaseModel):
    status: str | None = None
    notes: str | None = None
    email: str | None = None  # change the recipient (only before anything was sent to this contact)


def _change_contact_email(db: Session, c: Contact, new: str) -> None:
    from app.services.contacts import hunter_verify
    from app.utils import EMAIL_RE

    new = new.strip().lower()
    if not EMAIL_RE.fullmatch(new):
        raise HTTPException(400, "That doesn't look like an email address")
    if new == c.email:
        return
    if db.scalar(select(EmailSent.id).where(EmailSent.contact_id == c.id)) or db.scalar(
            select(Draft.id).where(Draft.contact_id == c.id, Draft.status == DraftStatus.SENDING)):
        raise HTTPException(400, "This contact was already emailed; a follow-up must go to the same address")
    if is_suppressed(db, new):
        raise HTTPException(400, "This email or domain is on the suppression list")
    if db.scalar(select(Contact.id).where(Contact.email == new, Contact.id != c.id)):
        raise HTTPException(409, "Another contact already has this email")
    v = hunter_verify(db, new)  # 1 verification credit if available
    if v == Deliverability.INVALID:
        raise HTTPException(400, "Hunter says this address does not exist")
    # You typed it yourself: trust it unless Hunter confirmed it
    c.email, c.email_source = new, "manual"
    c.deliverability = Deliverability.VALID if v == Deliverability.VALID else Deliverability.LIKELY
    c.verification_detail = {"verified": "hunter" if v else "unavailable", "changed_in_review": True}
    # A new recipient needs a fresh approval
    for d in db.scalars(select(Draft).where(
            Draft.contact_id == c.id,
            Draft.status.in_([DraftStatus.PENDING, DraftStatus.APPROVED, DraftStatus.FAILED]))):
        d.status, d.approved_at, d.force_unverified, d.error = DraftStatus.PENDING, None, False, None


@router.post("/contacts/{cid}/verify")
def verify_contact(cid: int, db: Session = Depends(get_db)):
    """Check the email with Hunter now (1 verification credit)."""
    from app.services.contacts import hunter_verify

    c = db.get(Contact, cid)
    if not c:
        raise HTTPException(404)
    if not get_settings().hunter_api_key:
        raise HTTPException(400, "HUNTER_API_KEY is not set in .env (restart the backend after adding it)")
    row = quota._row(db, "hunter", "verify")
    if row.disabled_reason:
        raise HTTPException(400, f"Hunter verification is turned off this month: {row.disabled_reason}")
    if quota.remaining(db, "hunter", "verify") <= 0:
        raise HTTPException(400, "No Hunter verification credits left this month")
    v = hunter_verify(db, c.email)
    db.commit()  # keep the credit count and any 'disabled' reason even if we fail below
    if v is None:
        reason = quota._row(db, "hunter", "verify").disabled_reason or "Hunter did not answer; try again later"
        raise HTTPException(502, f"Could not verify: {reason}")
    c.deliverability = v
    c.verification_detail = {**(c.verification_detail or {}), "verified": "hunter"}
    db.commit()
    return contact_out(c)


@router.patch("/contacts/{cid}")
def patch_contact(cid: int, body: ContactPatch, db: Session = Depends(get_db)):
    c = db.get(Contact, cid)
    if not c:
        raise HTTPException(404)
    if body.notes is not None:
        c.notes = body.notes
    if body.email:
        _change_contact_email(db, c, body.email)
    if body.status:
        allowed = {ContactStatus.REPLIED, ContactStatus.INTERVIEW, ContactStatus.REJECTED, ContactStatus.DO_NOT_CONTACT}
        if body.status not in allowed:
            raise HTTPException(400, f"status must be one of {sorted(allowed)}")
        if body.status == ContactStatus.DO_NOT_CONTACT:
            suppress(db, email=c.email, reason="manual")
        elif body.status == ContactStatus.REJECTED:
            suppress(db, domain=email_domain(c.email), reason="rejection", note=f"{c.email} (manual)")
        c.status = body.status
        from app.services.suppression import skip_open_drafts

        skip_open_drafts(db, c, f"status set to {body.status}")
    db.commit()
    return contact_out(c)


# ------------------------------------------------------------------ drafts


@router.get("/drafts")
def list_drafts(status: str = DraftStatus.PENDING, db: Session = Depends(get_db)):
    q = select(Draft).where(Draft.status == status).order_by(Draft.created_at)
    rank = {Deliverability.VALID: 0, Deliverability.LIKELY: 1, Deliverability.UNVERIFIED: 2, Deliverability.INVALID: 3}
    drafts = sorted(db.scalars(q), key=lambda d: rank.get(d.contact.deliverability, 2))  # verified first
    return [draft_out(d) for d in drafts]


class DraftEdit(BaseModel):
    subject: str | None = None
    body: str | None = None


def _editable(db: Session, did: int) -> Draft:
    d = db.get(Draft, did)
    if not d:
        raise HTTPException(404)
    if d.status not in (DraftStatus.PENDING, DraftStatus.APPROVED, DraftStatus.FAILED):
        raise HTTPException(409, f"Draft is {d.status}")
    return d


@router.patch("/drafts/{did}")
def edit_draft(did: int, body: DraftEdit, db: Session = Depends(get_db)):
    d = _editable(db, did)
    if body.subject is not None:
        d.subject = body.subject.strip()
    if body.body is not None:
        d.body = body.body.strip()
    d.edited = True
    d.status = DraftStatus.PENDING  # an edit always needs a fresh approval
    d.approved_at = None
    db.commit()
    return draft_out(d)


class ApproveRequest(BaseModel):
    force_unverified: bool = False


@router.post("/drafts/{did}/approve")
def approve(did: int, req: ApproveRequest, db: Session = Depends(get_db)):
    d = _editable(db, did)
    c = d.contact
    if is_suppressed(db, c.email):
        raise HTTPException(400, "Recipient is on the suppression list")
    if c.deliverability == Deliverability.INVALID:
        raise HTTPException(400, "Email address is invalid")
    if c.deliverability == Deliverability.UNVERIFIED and not req.force_unverified:
        raise HTTPException(400, "Address is unverified: approve with 'send anyway' to confirm")
    d.status, d.approved_at, d.force_unverified, d.error = DraftStatus.APPROVED, utcnow(), req.force_unverified, None
    db.commit()
    return draft_out(d)


@router.post("/drafts/{did}/skip")
def skip(did: int, db: Session = Depends(get_db)):
    d = _editable(db, did)
    d.status = DraftStatus.SKIPPED
    db.commit()
    return draft_out(d)


@router.post("/drafts/{did}/unapprove")
def unapprove(did: int, db: Session = Depends(get_db)):
    d = _editable(db, did)
    d.status, d.approved_at = DraftStatus.PENDING, None
    db.commit()
    return draft_out(d)


@router.post("/drafts/{did}/regenerate")
def regenerate(did: int, db: Session = Depends(get_db)):
    d = db.get(Draft, did)
    if not d:
        raise HTTPException(404)
    try:
        new = drafting.regenerate(db, d)
    except (ValueError, LLMError) as e:
        raise HTTPException(400, str(e))
    if not new:
        raise HTTPException(400, "Could not regenerate (contact no longer eligible or no active resume)")
    return draft_out(new)


# ------------------------------------------------------------------ tracking


@router.get("/sent")
def list_sent(db: Session = Depends(get_db)):
    rows = db.scalars(select(EmailSent).order_by(EmailSent.sent_at.desc()).limit(500))
    out = []
    for s in rows:
        c = db.get(Contact, s.contact_id)
        out.append({"id": s.id, "kind": s.kind, "to_email": s.to_email, "subject": s.subject,
                    "sent_at": _dt(s.sent_at), "contact": contact_out(c),
                    "replies": [{"id": r.id, "classification": r.classification, "snippet": r.snippet,
                                 "received_at": _dt(r.received_at)} for r in s.replies]})
    return out


@router.get("/replies")
def list_replies(db: Session = Depends(get_db)):
    rows = db.scalars(select(Reply).order_by(Reply.received_at.desc()).limit(300))
    return [{"id": r.id, "from_email": r.from_email, "classification": r.classification, "snippet": r.snippet,
             "body": r.body, "received_at": _dt(r.received_at), "email_sent_id": r.email_sent_id}
            for r in rows]


# ------------------------------------------------------------------ suppressions


@router.get("/suppressions")
def list_suppressions(db: Session = Depends(get_db)):
    return [{"id": s.id, "email": s.email, "domain": s.domain, "reason": s.reason, "note": s.note,
             "created_at": _dt(s.created_at)} for s in db.scalars(select(Suppression).order_by(Suppression.id.desc()))]


class SuppressionCreate(BaseModel):
    email: str | None = None
    domain: str | None = None
    note: str | None = None


@router.post("/suppressions")
def add_suppression(body: SuppressionCreate, db: Session = Depends(get_db)):
    if not body.email and not body.domain:
        raise HTTPException(400, "Give an email or a domain")
    suppress(db, email=body.email, domain=normalize_domain(body.domain) if body.domain else None,
             reason="manual", note=body.note)
    db.commit()
    return {"ok": True}


@router.delete("/suppressions/{sid}")
def delete_suppression(sid: int, db: Session = Depends(get_db)):
    s = db.get(Suppression, sid)
    if not s:
        raise HTTPException(404)
    if s.reason in ("unsubscribe", "rejection"):
        raise HTTPException(400, "Opt-outs and rejections are permanent and can't be removed here")
    db.delete(s)
    db.commit()
    return {"ok": True}


# ------------------------------------------------------------------ portfolio


def resume_out(r: ResumeVersion, full: bool = False) -> dict:
    d = {"id": r.id, "filename": r.filename, "is_active": r.is_active, "created_at": _dt(r.created_at),
         "name": r.profile.get("full_name"), "projects": len(r.profile.get("projects", []))}
    if full:
        d["profile"] = r.profile
    return d


@router.get("/portfolio")
def list_resumes(db: Session = Depends(get_db)):
    return [resume_out(r) for r in db.scalars(select(ResumeVersion).order_by(ResumeVersion.id.desc()))]


@router.get("/portfolio/active")
def active_resume(db: Session = Depends(get_db)):
    r = portfolio.get_active(db)
    return resume_out(r, full=True) if r else None


@router.post("/portfolio/upload")
async def upload_resume(file: UploadFile = File(...), db: Session = Depends(get_db)):
    data = await file.read()
    try:
        rv = portfolio.scan_resume(db, file.filename or "resume", data)
    except portfolio.ResumeError as e:
        raise HTTPException(400, str(e))
    except LLMError as e:
        raise HTTPException(502, f"The AI model could not read the resume: {e}")
    return resume_out(rv, full=True)


class ProfileUpdate(BaseModel):
    profile: dict


@router.put("/portfolio/{rid}/profile")
def update_profile(rid: int, body: ProfileUpdate, db: Session = Depends(get_db)):
    """Correct or extend the extracted profile (e.g. add a GitHub link the PDF didn't expose)."""
    from app.prompts import Profile

    r = db.get(ResumeVersion, rid)
    if not r:
        raise HTTPException(404)
    try:
        r.profile = Profile.model_validate(body.profile).model_dump()
    except Exception as e:
        raise HTTPException(400, f"Invalid profile: {e}")
    db.commit()
    return resume_out(r, full=True)


@router.post("/portfolio/{rid}/activate")
def activate(rid: int, db: Session = Depends(get_db)):
    if not db.get(ResumeVersion, rid):
        raise HTTPException(404)
    portfolio.set_active(db, rid)
    return {"ok": True}
