from datetime import date, timedelta

import pytest
from sqlalchemy.exc import IntegrityError

from app.models import Company, Contact, ContactStatus, Draft, DraftStatus, EmailSent, Suppression, utcnow
from app.services import discovery, drafting, sending
from app.services.contacts import apply_pattern, classify_role, split_name
from app.services.replies import poll_replies
from app.services.suppression import suppress
from app.utils import extract_numbers, normalize_domain, normalize_name


# ----------------------------------------------------------------- helpers

def test_normalizers():
    assert normalize_domain("https://www.Acme.ai/about") == "acme.ai"
    assert normalize_domain("not a domain") is None
    assert normalize_name("Acme Technologies Pvt. Ltd.") == normalize_name("acme")
    assert extract_numbers("cut latency 40% to 120ms, 1,200 users, v2") == {"40", "120", "1200"}


def test_contact_helpers():
    assert classify_role("Co-founder & CTO") == "cto"
    assert classify_role("Founder, CEO") == "founder"
    assert classify_role("Engineering Manager") == "eng_manager"
    assert split_name("Ravi K. Kumar") == ("Ravi", "Kumar")
    assert apply_pattern("{first}.{last}", "Ravi", "Kumar", "x.com") == "ravi.kumar@x.com"
    assert apply_pattern("{f}{last}", "Ravi", None, "x.com") is None


# ----------------------------------------------------------------- discovery

def test_stage_and_date_filter_and_dedupe(db):
    recent = date.today() - timedelta(days=10)
    old = date.today() - timedelta(days=200)
    C = discovery.Candidate
    cands = [
        C(name="Good Seed", source="inc42", stage="Seed", funding_date=recent, website="goodseed.io"),
        C(name="Late Stage", source="inc42", stage="series c", funding_date=recent),
        C(name="Old Round", source="entrackr", stage="seed", funding_date=old),
        C(name="Good Seed Pvt Ltd", source="entrackr", stage="seed", funding_date=recent),  # dup by name
        C(name="Other", source="entrackr", stage="pre-series A", funding_date=recent, website="https://goodseed.io"),  # dup domain
        C(name="YC Co", source="yc", stage="seed", website="yc.co"),  # YC skips date rule
    ]
    saved = discovery.save_candidates(db, cands)
    assert sorted(c.name for c in saved) == ["Good Seed", "YC Co"]


def test_suppressed_domain_not_rediscovered(db):
    suppress(db, domain="nope.com", reason="unsubscribe")
    db.commit()
    saved = discovery.save_candidates(db, [discovery.Candidate(name="Nope", source="yc", website="nope.com")])
    assert saved == []


# ----------------------------------------------------------------- drafting

def test_fabrication_warnings():
    w = drafting.fabrication_warnings(
        "I scaled it to 50k users, see https://github.com/ashadev and https://evil.example/x",
        grounding="github.com/ashadev 12k", research={"facts": []})
    text = " ".join(w)
    assert "'50'" in text and "evil.example" in text and "github.com/ashadev" not in text.split("evil")[0][-30:]


def test_draft_initial_once(db, llm, resume, contact):
    d = drafting.draft_initial(db, contact)
    assert d and d.status == DraftStatus.PENDING and d.kind == "initial"
    assert not any("Number" in w for w in d.warnings)  # 12k is grounded in the resume
    assert drafting.draft_initial(db, contact) is None  # never twice


def test_db_enforces_one_draft_per_kind(db, contact):
    db.add(Draft(contact_id=contact.id, kind="followup", subject="a", body="b"))
    db.add(Draft(contact_id=contact.id, kind="followup", subject="a", body="b"))
    with pytest.raises(IntegrityError):
        db.commit()
    db.rollback()


# ----------------------------------------------------------------- sending guards

def _approved(db, contact, kind="initial"):
    d = Draft(contact_id=contact.id, kind=kind, subject="hi", body="body", status=DraftStatus.APPROVED,
              approved_at=utcnow())
    db.add(d)
    db.commit()
    return d


def test_unapproved_never_sent(db, gmail, contact):
    d = Draft(contact_id=contact.id, kind="initial", subject="hi", body="b")
    db.add(d)
    db.commit()
    assert sending.send_tick(db)["sent"] is False
    with pytest.raises(PermissionError):
        sending.send_draft(db, d)
    assert gmail.sent == []


def test_approved_is_sent_and_tracked(db, gmail, contact):
    sending._next_send_at = None
    d = _approved(db, contact)
    res = sending.send_tick(db)
    assert res["sent"] is True
    assert gmail.sent[0]["to"] == "ravi@acmepay.com"
    db.refresh(contact)
    assert contact.status == ContactStatus.SENT and d.status == DraftStatus.SENT
    # spacing: an immediate second tick must not send
    other = Contact(company_id=contact.company_id + 0, email="x@other.com", email_source="manual",
                    deliverability="valid")
    co2 = Company(name="Other", normalized_name="other", domain="other.com", source="yc")
    db.add(co2)
    db.flush()
    other.company_id = co2.id
    db.add(other)
    db.commit()
    _approved(db, other)
    assert sending.send_tick(db)["sent"] is False


def test_suppressed_and_unverified_blocked(db, gmail, contact):
    d = _approved(db, contact)
    suppress(db, email=contact.email, reason="unsubscribe")
    db.commit()
    db.refresh(d)
    assert d.status == DraftStatus.SKIPPED  # suppression kills open drafts
    contact.status = ContactStatus.NEW
    contact.deliverability = "unverified"
    db.delete(db.query(Suppression).one())
    d.status = DraftStatus.APPROVED
    db.commit()
    assert sending.check_sendable(db, d) == "unverified address needs 'send anyway'"
    d.force_unverified = True
    db.commit()
    assert sending.check_sendable(db, d) is None


def test_daily_cap(db, gmail, contact, monkeypatch):
    from app.config import get_settings

    monkeypatch.setattr(get_settings(), "daily_send_limit", 0)
    d = _approved(db, contact)
    assert sending.check_sendable(db, d) == "daily send limit reached"


def test_followup_rules(db, gmail, contact):
    sending._next_send_at = None
    d = _approved(db, contact)
    sending.send_draft(db, d)
    sent = db.query(EmailSent).one()
    f = _approved(db, contact, kind="followup")
    assert sending.check_sendable(db, f) == "follow-up not due yet"
    sent.sent_at = utcnow() - timedelta(days=6)
    db.commit()
    assert sending.check_sendable(db, f) is None
    sending.send_draft(db, f)
    assert gmail.sent[1]["thread_id"] == gmail.sent[0]["thread_id"]  # same thread
    assert gmail.sent[1]["in_reply_to"]


def test_followup_due_and_reply_blocks(db, llm, gmail, resume, contact):
    llm.responses["ReplyClassification"] = {"category": "interested", "reason": "x"}
    d = _approved(db, contact)
    sending.send_draft(db, d)
    sent = db.query(EmailSent).one()
    sent.sent_at = utcnow() - timedelta(days=6)
    db.commit()
    assert [s.id for s in drafting.followup_due(db)] == [sent.id]
    gmail.add_reply(sent.gmail_thread_id, "ravi@acmepay.com", "Sounds good, send your resume")
    poll_replies(db)
    db.refresh(contact)
    assert contact.status == ContactStatus.REPLIED
    assert drafting.followup_due(db) == []


# ----------------------------------------------------------------- replies

def test_reply_no_means_never_again(db, llm, gmail, contact):
    d = _approved(db, contact)
    sending.send_draft(db, d)
    sent = db.query(EmailSent).one()
    gmail.add_reply(sent.gmail_thread_id, "ravi@acmepay.com", "No.\n\nOn Tue ... wrote:")
    assert poll_replies(db)["new_replies"] == 1
    db.refresh(contact)
    assert contact.status == ContactStatus.DO_NOT_CONTACT
    sup = {(s.email, s.domain) for s in db.query(Suppression)}
    assert ("ravi@acmepay.com", None) in sup and (None, "acmepay.com") in sup
    assert poll_replies(db)["new_replies"] == 0  # idempotent


def test_rejection_suppresses_company(db, llm, gmail, contact):
    llm.responses["ReplyClassification"] = {"category": "rejection", "reason": "not hiring"}
    colleague = Contact(company_id=contact.company_id, email="ceo@acmepay.com", email_source="hunter",
                        deliverability="valid", role="founder")
    db.add(colleague)
    db.commit()
    pending = Draft(contact_id=colleague.id, kind="initial", subject="s", body="b")
    db.add(pending)
    sending.send_draft(db, _approved(db, contact))
    sent = db.query(EmailSent).one()
    gmail.add_reply(sent.gmail_thread_id, "ravi@acmepay.com", "Thanks but we're not hiring right now.")
    poll_replies(db)
    db.refresh(contact), db.refresh(colleague), db.refresh(pending)
    assert contact.status == ContactStatus.REJECTED
    assert colleague.status == ContactStatus.DO_NOT_CONTACT
    assert pending.status == DraftStatus.SKIPPED


def test_out_of_office_ignored(db, llm, gmail, contact):
    llm.responses["ReplyClassification"] = {"category": "out_of_office", "reason": "auto"}
    sending.send_draft(db, _approved(db, contact))
    sent = db.query(EmailSent).one()
    gmail.add_reply(sent.gmail_thread_id, "ravi@acmepay.com", "I'm away until Monday.")
    poll_replies(db)
    db.refresh(contact)
    assert contact.status == ContactStatus.SENT
