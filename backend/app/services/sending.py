"""Send queue. Every guard is re-checked right before each send.

Nothing is sent unless: the draft is approved (claimed atomically), the contact/domain is
not suppressed, the daily cap is not reached, we are inside the send window, no one else at
the same company was emailed recently, and for follow-ups the initial email got no reply.
"""

import logging
import random
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from app.config import get_settings
from app.gmail import get_gmail
from app.models import (
    Contact, ContactStatus, Deliverability, Draft, DraftStatus, EmailSent, ResumeVersion, utcnow,
)
from app.services.suppression import is_suppressed

log = logging.getLogger(__name__)

_next_send_at: datetime | None = None


def as_utc(dt: datetime) -> datetime:
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def local_now() -> datetime:
    return datetime.now(ZoneInfo(get_settings().timezone))


def in_send_window(now: datetime | None = None) -> bool:
    s = get_settings()
    now = now or local_now()
    if s.send_weekdays_only and now.weekday() >= 5:
        return False
    return s.send_window_start_hour <= now.hour < s.send_window_end_hour


def sent_today(db: Session, now: datetime | None = None) -> int:
    now = now or local_now()
    start_local = now.replace(hour=0, minute=0, second=0, microsecond=0)
    start_utc = start_local.astimezone(timezone.utc)
    return db.scalar(select(func.count(EmailSent.id)).where(EmailSent.sent_at >= start_utc)) or 0


def resume_attachment(db: Session, draft: Draft) -> ResumeVersion | None:
    """The resume file to attach: the version the draft was written from, else the active one."""
    for rv in (db.get(ResumeVersion, draft.resume_version_id) if draft.resume_version_id else None,
               db.scalar(select(ResumeVersion).where(ResumeVersion.is_active.is_(True)))):
        if rv is not None and rv.file_data:
            return rv
    return None


def check_sendable(db: Session, draft: Draft) -> str | None:
    """Return None if OK to send, else the reason it's blocked."""
    s = get_settings()
    contact: Contact = draft.contact
    if draft.status != DraftStatus.APPROVED:
        return "draft not approved"
    if is_suppressed(db, contact.email):
        return "recipient or domain is on the suppression list"
    if contact.deliverability == Deliverability.INVALID:
        return "email address is invalid"
    if contact.deliverability == Deliverability.UNVERIFIED and not draft.force_unverified:
        return "unverified address needs 'send anyway'"
    if draft.kind == "initial":
        if contact.status != ContactStatus.NEW:
            return f"contact status is {contact.status}"
        cutoff = utcnow() - timedelta(days=s.company_cooldown_days)
        recent = db.scalar(
            select(func.count(EmailSent.id))
            .join(Contact, Contact.id == EmailSent.contact_id)
            .where(Contact.company_id == contact.company_id, EmailSent.sent_at >= cutoff)
        )
        if recent:
            return "someone at this company was emailed in the last few days"
    else:
        if contact.status != ContactStatus.SENT:
            return f"contact status is {contact.status}"
        initial = db.scalar(select(EmailSent).where(EmailSent.contact_id == contact.id, EmailSent.kind == "initial"))
        if initial is None:
            return "no initial email sent"
        if initial.replies:
            return "contact already replied"
        if as_utc(initial.sent_at) > utcnow() - timedelta(days=s.followup_after_days):
            return "follow-up not due yet"
        if db.scalar(select(EmailSent.id).where(EmailSent.contact_id == contact.id, EmailSent.kind == "followup")):
            return "follow-up already sent"
    if sent_today(db) >= s.daily_send_limit:
        return "daily send limit reached"
    if s.attach_resume and resume_attachment(db, draft) is None:
        return "no resume file to attach: upload your resume again on the Portfolio tab"
    return None


def send_draft(db: Session, draft: Draft) -> EmailSent:
    """Claim, re-check, send. Raises on any blocker."""
    reason = check_sendable(db, draft)
    if reason:
        raise PermissionError(reason)
    claimed = db.execute(
        update(Draft).where(Draft.id == draft.id, Draft.status == DraftStatus.APPROVED)
        .values(status=DraftStatus.SENDING)
    ).rowcount
    db.commit()
    if claimed != 1:
        raise PermissionError("draft was changed or claimed by another worker")
    db.refresh(draft)
    contact = draft.contact

    thread_id = in_reply_to = None
    if draft.kind == "followup":
        initial = db.scalar(select(EmailSent).where(EmailSent.contact_id == contact.id, EmailSent.kind == "initial"))
        thread_id, in_reply_to = initial.gmail_thread_id, initial.rfc_message_id
    s = get_settings()
    rv = resume_attachment(db, draft) if s.attach_resume else None
    attachment = (rv.filename, rv.file_data) if rv else None
    html = None
    if s.email_link_buttons:
        from app.services.email_html import render_html

        profile_rv = rv
        if profile_rv is None and draft.resume_version_id:
            profile_rv = db.get(ResumeVersion, draft.resume_version_id)
        html = render_html(draft.body, (profile_rv.profile if profile_rv else {}).get("links"))
    try:
        res = get_gmail().send(to=contact.email, subject=draft.subject, body=draft.body,
                               thread_id=thread_id, in_reply_to=in_reply_to, attachment=attachment,
                               html=html)
    except Exception as e:
        draft.status, draft.error = DraftStatus.FAILED, f"send failed: {e}"[:1000]
        db.commit()
        raise
    sent = EmailSent(
        draft_id=draft.id, contact_id=contact.id, kind=draft.kind, to_email=contact.email,
        subject=draft.subject, gmail_message_id=res["id"], gmail_thread_id=res["threadId"],
        rfc_message_id=res.get("rfc_message_id"),
    )
    db.add(sent)
    draft.status, draft.error = DraftStatus.SENT, None
    if draft.kind == "initial":
        contact.status = ContactStatus.SENT
    db.commit()
    log.info("sent %s email to %s", draft.kind, contact.email)
    return sent


def send_tick(db: Session) -> dict:
    """Called every couple of minutes by the scheduler: sends at most ONE email, spaced out."""
    global _next_send_at
    s = get_settings()
    now = utcnow()
    if not in_send_window():
        return {"sent": False, "why": "outside send window"}
    if sent_today(db) >= s.daily_send_limit:
        return {"sent": False, "why": "daily limit reached"}
    if _next_send_at is None:
        last = db.scalar(select(func.max(EmailSent.sent_at)))
        _next_send_at = as_utc(last) + timedelta(minutes=s.min_gap_minutes) if last else now
    if now < _next_send_at:
        return {"sent": False, "why": f"spacing: next send after {_next_send_at:%H:%M} UTC"}

    approved = db.scalars(
        select(Draft).where(Draft.status == DraftStatus.APPROVED).order_by(Draft.approved_at)
    ).all()
    for d in approved:
        reason = check_sendable(db, d)
        if reason:
            if reason in ("recipient or domain is on the suppression list", "contact already replied") or \
                    reason.startswith("contact status"):
                d.status, d.error = DraftStatus.SKIPPED, reason
                db.commit()
            continue
        try:
            send_draft(db, d)
        except Exception as e:
            log.warning("send failed for draft %s: %s", d.id, e)
            return {"sent": False, "why": f"error: {e}"}
        _next_send_at = utcnow() + timedelta(minutes=random.uniform(s.min_gap_minutes, s.max_gap_minutes))
        return {"sent": True, "draft_id": d.id}
    return {"sent": False, "why": "nothing approved and sendable"}
