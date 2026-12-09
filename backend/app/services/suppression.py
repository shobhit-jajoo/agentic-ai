"""Do-not-contact list. Checked by every draft and send path."""

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.models import Contact, ContactStatus, Draft, DraftStatus, Suppression
from app.utils import email_domain


def is_suppressed(db: Session, email: str) -> Suppression | None:
    email = email.lower().strip()
    return db.scalar(
        select(Suppression).where(
            or_(Suppression.email == email, Suppression.domain == email_domain(email))
        )
    )


def domain_suppressed(db: Session, domain: str | None) -> bool:
    return bool(domain) and db.scalar(select(Suppression.id).where(Suppression.domain == domain)) is not None


def suppress(
    db: Session,
    *,
    email: str | None = None,
    domain: str | None = None,
    reason: str,
    note: str | None = None,
) -> None:
    """Add email and/or domain to the suppression list, mark matching contacts and kill
    any unsent drafts for them. Idempotent."""
    email = email.lower().strip() if email else None
    if email and not db.scalar(select(Suppression).where(Suppression.email == email)):
        db.add(Suppression(email=email, reason=reason, note=note))
    if domain and not db.scalar(
        select(Suppression).where(Suppression.domain == domain, Suppression.email.is_(None))
    ):
        db.add(Suppression(domain=domain, reason=reason, note=note))
    db.flush()

    conds = []
    if email:
        conds.append(Contact.email == email)
    if domain:
        conds.append(Contact.email.like(f"%@{domain}"))
    if not conds:
        return
    for c in db.scalars(select(Contact).where(or_(*conds))):
        if c.email == email and reason == "bounce":
            c.status = ContactStatus.BOUNCED
        elif c.status in (ContactStatus.NEW, ContactStatus.SENT, ContactStatus.REPLIED):
            # Keep informative end states (interview / rejected / bounced) as they are.
            c.status = ContactStatus.DO_NOT_CONTACT
        for d in c.drafts:
            if d.status in (DraftStatus.PENDING, DraftStatus.APPROVED):
                d.status = DraftStatus.SKIPPED
                d.error = f"suppressed: {reason}"
    db.flush()


def skip_open_drafts(db: Session, contact: Contact, why: str) -> None:
    for d in db.scalars(select(Draft).where(Draft.contact_id == contact.id)):
        if d.status in (DraftStatus.PENDING, DraftStatus.APPROVED):
            d.status = DraftStatus.SKIPPED
            d.error = why
