"""Detect replies and bounces in Gmail; update statuses and the suppression list."""

import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.gmail import get_gmail
from app.llm import LLMError, get_llm
from app.models import Contact, ContactStatus, EmailSent, Reply
from app.prompts import REPLY_SYSTEM, ReplyClassification
from app.services.suppression import skip_open_drafts, suppress
from app.utils import email_domain

log = logging.getLogger(__name__)

CATEGORIES = {"interested", "interview", "rejection", "unsubscribe", "out_of_office", "bounce", "other"}
_STOP_WORDS = ("unsubscribe", "stop emailing", "remove me", "do not contact", "don't contact")


def classify(text: str) -> str:
    stripped = text.strip().lower()
    first_line = stripped.splitlines()[0].strip(" .!") if stripped else ""
    if first_line in ("no", "nope", "stop"):
        return "unsubscribe"  # our opt-out line asks people to reply 'no'
    try:
        res = get_llm().parse(ReplyClassification, system=REPLY_SYSTEM, content=text[:6000],
                              fast=True, effort="low", max_tokens=1000)
        cat = res.category.strip().lower()
        return cat if cat in CATEGORIES else "other"
    except LLMError:
        return "unsubscribe" if any(w in stripped for w in _STOP_WORDS) else "other"


def apply_classification(db: Session, contact: Contact, category: str) -> None:
    domain = email_domain(contact.email)
    if category == "out_of_office":
        return  # not a real reply; follow-up stays eligible
    if category == "bounce":
        suppress(db, email=contact.email, reason="bounce")
        return
    skip_open_drafts(db, contact, f"contact replied ({category})")
    if category == "unsubscribe":
        suppress(db, email=contact.email, domain=domain, reason="unsubscribe")
        contact.status = ContactStatus.DO_NOT_CONTACT
    elif category == "rejection":
        suppress(db, domain=domain, reason="rejection", note=f"{contact.email} said no")
        contact.status = ContactStatus.REJECTED
    elif category == "interview":
        contact.status = ContactStatus.INTERVIEW
    elif contact.status in (ContactStatus.SENT, ContactStatus.NEW):
        contact.status = ContactStatus.REPLIED


def poll_replies(db: Session, lookback_days: int = 60) -> dict:
    gmail = get_gmail()
    me = gmail.my_email()
    since = datetime.now(timezone.utc) - timedelta(days=lookback_days)
    sent_rows = db.scalars(select(EmailSent).where(EmailSent.sent_at >= since)).all()
    our_ids = {s.gmail_message_id for s in sent_rows}
    known = set(db.scalars(select(Reply.gmail_message_id)).all())
    new = 0

    by_thread: dict[str, EmailSent] = {}
    for s in sent_rows:  # follow-ups share the thread; keep the latest email per thread
        by_thread[s.gmail_thread_id] = s
    for thread_id, sent in by_thread.items():
        contact = db.get(Contact, sent.contact_id)
        if contact.status in (ContactStatus.DO_NOT_CONTACT, ContactStatus.BOUNCED):
            continue
        try:
            msgs = gmail.get_thread(thread_id)
        except Exception as e:
            log.warning("thread %s: %s", thread_id, e)
            continue
        for m in msgs:
            if m["id"] in our_ids or m["id"] in known or m["from"] == me:
                continue
            is_bounce = m["from"].startswith(("mailer-daemon", "postmaster"))
            category = "bounce" if is_bounce else classify(m["body"] or m["snippet"])
            db.add(Reply(
                email_sent_id=sent.id, gmail_message_id=m["id"], from_email=m["from"],
                snippet=m["snippet"][:1000], body=m["body"],
                received_at=datetime.fromtimestamp(m["internal_date_ms"] / 1000, tz=timezone.utc),
                classification=category,
            ))
            known.add(m["id"])
            apply_classification(db, contact, category)
            new += 1
        db.commit()

    new += _poll_bounces(db, sent_rows, known)
    return {"new_replies": new}


def _poll_bounces(db: Session, sent_rows: list[EmailSent], known: set[str]) -> int:
    """Bounces sometimes arrive outside the thread; match them by recipient address."""
    gmail = get_gmail()
    by_email = {s.to_email.lower(): s for s in sent_rows}
    n = 0
    try:
        ids = gmail.search("from:(mailer-daemon OR postmaster) newer_than:14d")
    except Exception as e:
        log.warning("bounce search failed: %s", e)
        return 0
    for mid in ids:
        if mid in known:
            continue
        m = gmail.get_message(mid)
        text = (m["body"] + " " + m["snippet"]).lower()
        for addr, sent in by_email.items():
            if addr in text:
                db.add(Reply(email_sent_id=sent.id, gmail_message_id=mid, from_email=m["from"],
                             snippet=m["snippet"][:1000], body=m["body"], classification="bounce",
                             received_at=datetime.fromtimestamp(m["internal_date_ms"] / 1000, tz=timezone.utc)))
                known.add(mid)
                apply_classification(db, db.get(Contact, sent.contact_id), "bounce")
                n += 1
                break
    db.commit()
    return n
