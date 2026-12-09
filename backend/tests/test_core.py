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


def test_approved_is_sent_and_tracked(db, gmail, contact, resume):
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


def test_suppressed_and_unverified_blocked(db, gmail, contact, resume):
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


def test_followup_rules(db, gmail, contact, resume):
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

def test_reply_no_means_never_again(db, llm, gmail, contact, resume):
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


def test_rejection_suppresses_company(db, llm, gmail, contact, resume):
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


def test_out_of_office_ignored(db, llm, gmail, contact, resume):
    llm.responses["ReplyClassification"] = {"category": "out_of_office", "reason": "auto"}
    sending.send_draft(db, _approved(db, contact))
    sent = db.query(EmailSent).one()
    gmail.add_reply(sent.gmail_thread_id, "ravi@acmepay.com", "I'm away until Monday.")
    poll_replies(db)
    db.refresh(contact)
    assert contact.status == ContactStatus.SENT


# ---------------------------------------------------------------- location targeting

def test_location_allowed_india_terms():
    from app.services.discovery import location_allowed, location_preferred

    assert location_allowed("Bengaluru, KA, India") is True
    assert location_allowed("Gurugram") is True
    assert location_allowed("San Francisco, CA, USA") is False
    assert location_allowed("Indianapolis, IN, USA") is False  # word match, not substring
    assert location_allowed(None) is None
    assert location_preferred("Bangalore") and not location_preferred("Mumbai")


def test_save_candidates_skips_companies_outside_india(db):
    from app.services.discovery import Candidate, save_candidates

    saved = save_candidates(db, [
        Candidate(name="UsCo", source="yc", website="https://usco.com", location="New York, NY, USA"),
        Candidate(name="BlrCo", source="yc", website="https://blrco.in", location="Bengaluru, India"),
        Candidate(name="NoLoc", source="yc", website="https://noloc.in"),
    ])
    assert {c.name for c in saved} == {"BlrCo", "NoLoc"}


def test_yc_keeps_only_indian_companies_bangalore_first(db, monkeypatch):
    from app.services import discovery

    def co(name, loc, regions):
        return {"name": name, "status": "Active", "website": f"https://{name}.com", "tags": [], "industry": "B2B",
                "all_locations": loc, "regions": regions, "batch": "X", "stage": "Early", "team_size": 5}

    batch = [co("sfco", "San Francisco, CA, USA", ["United States of America"]),
             co("mumco", "Mumbai, MH, India", ["India"]),
             co("blrco", "Bengaluru, KA, India", ["India"]),
             co("remote", "", ["Remote", "India"])]

    class Resp:
        def __init__(self, data): self.data = data
        def json(self): return self.data

    class Client:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def get(self, url):
            if url == discovery.YC_META:
                return Resp({"batches": {"x": {"count": 9, "api": "batch"}}})
            return Resp(batch if url == "batch" else [])

    monkeypatch.setattr(discovery, "http_client", lambda **kw: Client())
    names = [c.name for c in discovery.from_yc(db)]
    assert names == ["blrco", "mumco", "remote"]


def test_research_rejects_known_foreign_location(db):
    from app.models import Company, CompanyStatus
    from app.services.research import filter_and_research

    co = Company(name="Acme US", normalized_name="acme us", location="Austin, TX, USA", source="yc")
    db.add(co)
    db.commit()
    filter_and_research(db, co)
    assert co.status == CompanyStatus.REJECTED and "outside India" in co.filter_reason


def test_outreach_ask_reaches_sender_block(monkeypatch):
    from app.config import get_settings
    from app.services import drafting

    s = get_settings().model_copy(update={"outreach_ask": "a backend internship for summer 2027"})
    monkeypatch.setattr(drafting, "get_settings", lambda: s)
    assert drafting._sender_block({"full_name": "A"})["what_the_sender_is_asking_for"].endswith("2027")


def _founder_company(db):
    from app.models import Company

    co = Company(name="Zeta Labs", normalized_name="zetalabs", domain="zeta.dev", source="yc", status="researched",
                 research={"people": [{"full_name": "Meera Iyer", "title": "Co-founder & CEO", "role": "ceo"}]})
    db.add(co)
    db.commit()
    return co


def test_no_unverified_guesses_when_verification_unavailable(db, monkeypatch):
    from app.services import contacts

    monkeypatch.setattr(contacts, "has_mx", lambda d: True)
    monkeypatch.setattr(contacts, "hunter_domain_search", lambda db, d: ([], None))
    monkeypatch.setattr(contacts, "apollo_match", lambda *a: None)
    monkeypatch.setattr(contacts, "hunter_verify", lambda db, e: None)  # no key / credits used up
    co = _founder_company(db)
    assert contacts.find_contacts(db, co) == []
    assert co.status == "no_contacts"


def test_pattern_email_kept_only_if_hunter_confirms(db, monkeypatch):
    from app.services import contacts

    monkeypatch.setattr(contacts, "has_mx", lambda d: True)
    monkeypatch.setattr(contacts, "hunter_domain_search", lambda db, d: ([], "{first}"))
    monkeypatch.setattr(contacts, "hunter_verify", lambda db, e: "unverified")
    co = _founder_company(db)
    assert contacts.find_contacts(db, co) == []

    monkeypatch.setattr(contacts, "hunter_verify", lambda db, e: "valid")
    co.status = "researched"
    db.commit()
    saved = contacts.find_contacts(db, co)
    assert [c.email for c in saved] == ["meera@zeta.dev"] and saved[0].deliverability == "valid"


def test_resume_attached_and_required(db, gmail, contact, resume):
    sending._next_send_at = None
    d = _approved(db, contact)
    resume.file_data = None
    db.commit()
    assert "resume" in sending.check_sendable(db, d)
    resume.file_data = b"%PDF-1.4 cv"
    db.commit()
    sending.send_draft(db, d)
    assert gmail.sent[-1]["attachment"] == ("cv.txt", b"%PDF-1.4 cv")


def test_gmail_message_carries_attachment(monkeypatch):
    import base64
    import email

    from app.gmail import GmailClient

    captured = {}

    class Svc:
        def users(self): return self
        def messages(self): return self
        def send(self, userId, body):
            captured.update(body)
            return self
        def execute(self): return {"id": "1", "threadId": "t"}

    g = GmailClient.__new__(GmailClient)
    g._service, g._me = Svc(), "me@gmail.com"
    monkeypatch.setattr(GmailClient, "service", property(lambda self: self._service))
    g.send(to="x@y.com", subject="s", body="hello", attachment=("Asha_CV.pdf", b"%PDF-1.4"))
    msg = email.message_from_bytes(base64.urlsafe_b64decode(captured["raw"]))
    parts = [p for p in msg.walk() if p.get_filename()]
    assert parts[0].get_filename() == "Asha_CV.pdf" and parts[0].get_content_type() == "application/pdf"


def test_link_line_becomes_buttons():
    from app.services.email_html import render_html

    body = ("Hi Ravi,\n\nSee <my> work at https://x.dev/blog today.\n\n"
            "https://shobhitjajoo.in/ | https://www.linkedin.com/in/shobhit-jajoo/ | github.com/shobhit-jajoo\n\nBest")
    out = render_html(body, [{"label": "portfolio", "url": "https://shobhitjajoo.in/"}])
    assert ">Portfolio</a>" in out and ">LinkedIn</a>" in out and ">GitHub</a>" in out
    assert 'href="https://github.com/shobhit-jajoo"' in out
    assert '<a href="https://x.dev/blog">https://x.dev/blog</a>' in out  # inline link stays visible
    assert "&lt;my&gt;" in out  # text is escaped


def test_sent_email_has_html_with_buttons(db, gmail, contact, resume):
    sending._next_send_at = None
    d = _approved(db, contact)
    d.body = "Hi Ravi,\n\ngithub.com/ashadev\n\nAsha"
    db.commit()
    sending.send_draft(db, d)
    assert gmail.sent[-1]["body"] == d.body  # plain text unchanged
    assert ">GitHub</a>" in gmail.sent[-1]["html"]
