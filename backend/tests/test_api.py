from fastapi.testclient import TestClient

from app.db import get_db
from app.main import app
from app.models import Draft
from tests.conftest import PROFILE


def _client(db):
    def override():
        yield db

    app.dependency_overrides[get_db] = override
    return TestClient(app)


def test_approve_flow_and_unverified_needs_force(db, contact):
    c = _client(db)
    d = Draft(contact_id=contact.id, kind="initial", subject="s", body="b")
    db.add(d)
    db.commit()
    assert [x["id"] for x in c.get("/api/drafts").json()] == [d.id]

    r = c.patch(f"/api/drafts/{d.id}", json={"body": "edited body"})
    assert r.json()["edited"] is True and r.json()["status"] == "pending_review"

    contact.deliverability = "unverified"
    db.commit()
    assert c.post(f"/api/drafts/{d.id}/approve", json={}).status_code == 400
    r = c.post(f"/api/drafts/{d.id}/approve", json={"force_unverified": True})
    assert r.status_code == 200 and r.json()["status"] == "approved"

    # editing an approved draft resets it to pending (needs fresh approval)
    assert c.patch(f"/api/drafts/{d.id}", json={"subject": "new"}).json()["status"] == "pending_review"


def test_portfolio_upload(db, llm):
    llm.responses["Profile"] = PROFILE
    c = _client(db)
    text = ("Asha Dev - Backend engineer. Built RateLimiter handling 12k requests/sec. " * 10).encode()
    r = c.post("/api/portfolio/upload", files={"file": ("cv.txt", text, "text/plain")})
    assert r.status_code == 200, r.text
    assert r.json()["is_active"] is True and r.json()["profile"]["full_name"] == "Asha Dev"
    # same file again -> same version, no second LLM call
    c.post("/api/portfolio/upload", files={"file": ("cv.txt", text, "text/plain")})
    assert len([x for x in llm.calls if x[0] == "Profile"]) == 1
    assert c.post("/api/portfolio/upload", files={"file": ("cv.exe", b"x", "x")}).status_code == 400


def test_opt_outs_cannot_be_deleted(db, contact):
    c = _client(db)
    c.patch(f"/api/contacts/{contact.id}", json={"status": "do_not_contact"})
    sup = c.get("/api/suppressions").json()
    assert sup and sup[0]["email"] == "ravi@acmepay.com"
    c.post("/api/suppressions", json={"domain": "x.com"})
    rows = {s["reason"]: s["id"] for s in c.get("/api/suppressions").json()}
    assert c.delete(f"/api/suppressions/{rows['manual']}").status_code == 200


def test_manual_import_and_stats(db):
    c = _client(db)
    r = c.post("/api/companies/import", json={"csv_text": "name,website\nWellCo,wellco.dev\n"})
    assert r.json() == {"rows": 1, "saved": 1}
    s = c.get("/api/stats").json()
    assert s["companies"] == 1 and s["drafts_pending"] == 0


def test_delete_archived_companies_keeps_emailed_ones(db, company, contact):
    from app.models import Company, Contact, EmailSent

    c = _client(db)
    assert c.delete(f"/api/companies/{company.id}").status_code == 400  # must be archived first

    other = Company(name="Old Co", normalized_name="oldco", domain="old.co", source="yc", status="archived")
    db.add(other)
    db.flush()
    oc = Contact(company_id=other.id, full_name="A B", email="a@old.co", email_source="guess")
    db.add(oc)
    db.flush()
    db.add(Draft(contact_id=oc.id, kind="initial", subject="s", body="b"))
    # the fixture company was emailed, then archived: it must survive (sending history)
    d = Draft(contact_id=contact.id, kind="initial", subject="s", body="b", status="sent")
    db.add(d)
    db.flush()
    db.add(EmailSent(draft_id=d.id, contact_id=contact.id, kind="initial", to_email=contact.email,
                     subject="s", gmail_message_id="m1", gmail_thread_id="t1"))
    company.status = "archived"
    db.commit()

    assert c.post("/api/companies/delete-archived").json() == {"deleted": 1, "kept_emailed": 1}
    db.expire_all()
    assert db.get(Company, other.id) is None and db.get(Company, company.id) is not None
    assert db.query(Contact).filter_by(company_id=other.id).count() == 0
    assert c.delete(f"/api/companies/{company.id}").status_code == 400


def test_change_recipient_in_review(db, contact, monkeypatch):
    from app.services import contacts as contacts_svc

    monkeypatch.setattr(contacts_svc, "hunter_verify", lambda db, e: None)  # no credits
    c = _client(db)
    d = Draft(contact_id=contact.id, kind="initial", subject="s", body="b", status="approved")
    db.add(d)
    db.commit()

    assert c.patch(f"/api/contacts/{contact.id}", json={"email": "not an email"}).status_code == 400
    r = c.patch(f"/api/contacts/{contact.id}", json={"email": " Ravi.K@AcmePay.com "})
    assert r.status_code == 200 and r.json()["email"] == "ravi.k@acmepay.com"
    db.refresh(d)
    assert d.status == "pending_review"  # new recipient needs a fresh approval
    assert c.get("/api/drafts").json()[0]["contact"]["email"] == "ravi.k@acmepay.com"

    monkeypatch.setattr(contacts_svc, "hunter_verify", lambda db, e: "invalid")
    assert c.patch(f"/api/contacts/{contact.id}", json={"email": "nobody@acmepay.com"}).status_code == 400


def test_verify_contact_on_demand(db, contact, monkeypatch):
    from app.services import contacts as contacts_svc

    contact.deliverability = "unverified"
    db.commit()
    c = _client(db)
    monkeypatch.setattr("app.api.get_settings",
                        lambda: __import__("app.config", fromlist=["x"]).get_settings().model_copy(
                            update={"hunter_api_key": "k"}))
    monkeypatch.setattr(contacts_svc, "hunter_verify", lambda db, e: "valid")
    r = c.post(f"/api/contacts/{contact.id}/verify")
    assert r.status_code == 200 and r.json()["deliverability"] == "valid"

    monkeypatch.setattr(contacts_svc, "hunter_verify", lambda db, e: None)
    assert c.post(f"/api/contacts/{contact.id}/verify").status_code == 502


def test_hunter_lookup_selected_companies(db, contact, monkeypatch):
    from app.services import contacts as svc
    from app.models import Company

    contact.email, contact.email_source, contact.deliverability = "ravikumar@acmepay.com", "pattern", "unverified"
    d = Draft(contact_id=contact.id, kind="initial", subject="s", body="b", status="approved")
    db.add(d)
    db.commit()
    hits = [
        svc.Cand(email="ravi@acmepay.com", first="Ravi", last="Kumar", full_name="Ravi Kumar", title="CTO",
                 role="cto", source="hunter", deliverability="valid", confidence=95, detail={"hunter_verification": "valid"}),
        svc.Cand(email="neha@acmepay.com", first="Neha", last="Shah", full_name="Neha Shah", title="Co-founder & CEO",
                 role="founder", source="hunter", deliverability="likely", confidence=85),
    ]
    calls = []
    monkeypatch.setattr(svc, "hunter_domain_search", lambda db, dom: (calls.append(dom), (hits, "{first}"))[1])
    monkeypatch.setattr("app.api.get_settings", lambda: __import__("app.config", fromlist=["x"]).get_settings()
                        .model_copy(update={"hunter_api_key": "k"}))
    c = _client(db)
    r = c.post("/api/companies/hunter-lookup", json={"ids": [contact.company_id, contact.company_id]}).json()
    assert calls == ["acmepay.com"]  # one search per company, duplicates ignored
    res = r["results"][0]
    assert res["changed"] == 1 and res["updated"] == 1 and res["added"] == 1
    db.expire_all()
    assert contact.email == "ravi@acmepay.com" and contact.deliverability == "valid"
    assert db.get(Draft, d.id).status == "pending_review"  # new address needs re-approval
    co = db.get(Company, contact.company_id)
    assert co.source_meta["hunter"]["found"] == 2
    assert c.get("/api/companies").json()[0]["hunter"]["pattern"] == "{first}"


def test_review_lists_verified_first(db, company):
    from app.models import Contact

    c = _client(db)
    for i, deliv in enumerate(["unverified", "valid", "likely"]):
        ct = Contact(company_id=company.id, full_name=f"P {i}", email=f"p{i}@acmepay.com", email_source="x",
                     deliverability=deliv)
        db.add(ct)
        db.flush()
        db.add(Draft(contact_id=ct.id, kind="initial", subject="s", body="b"))
    db.commit()
    assert [x["contact"]["deliverability"] for x in c.get("/api/drafts").json()] == ["valid", "likely", "unverified"]


def test_address_warning_follows_current_verification(db, contact):
    c = _client(db)
    db.add(Draft(contact_id=contact.id, kind="initial", subject="s", body="b",
                 warnings=["Email address is an unverified pattern guess - approving requires 'send anyway'", "Number '9'"]))
    contact.deliverability = "valid"
    db.commit()
    assert c.get("/api/drafts").json()[0]["warnings"] == ["Number '9'"]
    contact.deliverability = "unverified"
    db.commit()
    assert any("unverified" in w for w in c.get("/api/drafts").json()[0]["warnings"])
