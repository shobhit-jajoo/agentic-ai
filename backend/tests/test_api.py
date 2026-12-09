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
