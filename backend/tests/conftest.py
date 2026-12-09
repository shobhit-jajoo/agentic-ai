import os

os.environ["DATABASE_URL"] = "sqlite://"
os.environ["SCHEDULER_ENABLED"] = "false"
os.environ["HUNTER_API_KEY"] = ""
os.environ["APOLLO_API_KEY"] = ""
os.environ["SEND_WEEKDAYS_ONLY"] = "false"
os.environ["SEND_WINDOW_START_HOUR"] = "0"
os.environ["SEND_WINDOW_END_HOUR"] = "24"

import pytest  # noqa: E402
from sqlalchemy.pool import StaticPool  # noqa: E402

from app import db as dbmod  # noqa: E402
from app.gmail import set_gmail  # noqa: E402
from app.llm import set_llm  # noqa: E402
from app.models import Company, Contact, Deliverability, ResumeVersion  # noqa: E402
from app.prompts import EmailDraft  # noqa: E402

PROFILE = {
    "full_name": "Asha Dev",
    "headline": "Backend engineer",
    "email": "asha@example.com",
    "location": "Bengaluru",
    "links": [{"label": "github", "url": "https://github.com/ashadev"}],
    "skills": ["Python", "PostgreSQL"],
    "projects": [
        {"name": "RateLimiter", "summary": "Distributed rate limiter", "stack": ["Go", "Redis"],
         "metrics": [{"value": "12k", "context": "requests/sec"}], "links": [], "backend_relevance": "core"},
    ],
    "experience": [], "education": [], "target_roles": ["Backend engineer"],
}


class FakeLLM:
    """Returns canned objects per schema; tests can override `responses`."""

    def __init__(self):
        self.responses = {}
        self.calls = []

    def parse(self, schema, **kw):
        self.calls.append((schema.__name__, kw))
        r = self.responses.get(schema.__name__)
        if callable(r):
            r = r(**kw)
        if r is None:
            raise AssertionError(f"no fake response for {schema.__name__}")
        return schema.model_validate(r) if isinstance(r, dict) else r

    def web_lookup(self, question, max_searches=3):
        return {}


class FakeGmail:
    def __init__(self):
        self.sent = []
        self.threads = {}
        self.messages = {}
        self.n = 0

    def my_email(self):
        return "asha@gmail.com"

    def send(self, *, to, subject, body, thread_id=None, in_reply_to=None, attachment=None, html=None):
        self.n += 1
        mid, tid = f"m{self.n}", thread_id or f"t{self.n}"
        self.sent.append({"to": to, "subject": subject, "body": body, "thread_id": tid, "in_reply_to": in_reply_to,
                          "attachment": attachment, "html": html})
        self.threads.setdefault(tid, []).append(
            {"id": mid, "threadId": tid, "from": "asha@gmail.com", "subject": subject,
             "internal_date_ms": 0, "snippet": body[:50], "body": body, "labels": []})
        return {"id": mid, "threadId": tid, "rfc_message_id": f"<{mid}@gmail.com>"}

    def get_thread(self, tid):
        return self.threads.get(tid, [])

    def get_message(self, mid):
        return self.messages[mid]

    def search(self, q, max_results=50):
        return list(self.messages)

    def add_reply(self, tid, frm, body):
        self.n += 1
        self.threads[tid].append({"id": f"r{self.n}", "threadId": tid, "from": frm, "subject": "Re",
                                  "internal_date_ms": 1_700_000_000_000, "snippet": body[:50], "body": body,
                                  "labels": []})


@pytest.fixture()
def db():
    engine = dbmod.init_engine("sqlite://")
    # one shared in-memory connection for all sessions
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    dbmod._engine = engine
    dbmod._SessionLocal = sessionmaker(bind=engine, expire_on_commit=False)
    dbmod.Base.metadata.create_all(engine)
    s = dbmod.SessionLocal()
    yield s
    s.close()
    dbmod.Base.metadata.drop_all(engine)


@pytest.fixture()
def llm():
    f = FakeLLM()
    f.responses["EmailDraft"] = EmailDraft(
        subject="backend at acme", body="Hi Ravi,\nYour ledger API handles payouts.\nI built RateLimiter at 12k rps.\nhttps://github.com/ashadev\nIf this isn't relevant, just reply 'no' and I won't follow up.\nAsha",
        project_used="RateLimiter", facts_used=["ledger API"], linkedin_note="Hi Ravi")
    set_llm(f)
    return f


@pytest.fixture()
def gmail():
    g = FakeGmail()
    set_gmail(g)
    return g


@pytest.fixture()
def resume(db):
    rv = ResumeVersion(filename="cv.txt", sha256="x" * 64, raw_text="Asha Dev github.com/ashadev 12k requests/sec",
                       profile=PROFILE, is_active=True, file_data=b"resume file")
    db.add(rv)
    db.commit()
    return rv


@pytest.fixture()
def company(db):
    c = Company(name="Acme Pay", normalized_name="acmepay", domain="acmepay.com", website="https://acmepay.com",
                source="yc", status="contacts_found",
                research={"summary": "Payouts API", "facts": [{"claim": "Acme offers a ledger API", "source_quote": "ledger API"}],
                          "best_project": "RateLimiter", "project_reason": "scale", "people": []})
    db.add(c)
    db.commit()
    return c


@pytest.fixture()
def contact(db, company):
    c = Contact(company_id=company.id, full_name="Ravi Kumar", first_name="Ravi", last_name="Kumar", title="CTO",
                role="cto", email="ravi@acmepay.com", email_source="hunter", deliverability=Deliverability.VALID)
    db.add(c)
    db.commit()
    return c
