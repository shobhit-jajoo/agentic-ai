"""Orchestrates the weekly run: discover -> filter+research -> contacts -> drafts."""

import logging
import threading
from datetime import datetime, timezone

from sqlalchemy import case, false, or_, select

from app.config import get_settings
from app.db import session_scope
from app.models import Company, CompanyStatus, Contact, ContactStatus, Draft
from app.services import contacts as contacts_svc
from app.services import discovery, drafting, research

log = logging.getLogger(__name__)

ALL_STAGES = ("discover", "research", "contacts", "drafts")
_lock = threading.Lock()
state: dict = {"running": False, "stage": None, "started_at": None, "finished_at": None, "report": None, "error": None}


def _preferred_first(s):
    """Companies in a preferred city (e.g. Bengaluru) get researched first."""
    terms = s.preferred_location_terms
    hit = or_(*[Company.location.ilike(f"%{t}%") for t in terms]) if terms else false()
    return case((hit, 0), else_=1)


def run_pipeline(stages: tuple[str, ...] = ALL_STAGES, sources: tuple[str, ...] = ("inc42", "entrackr", "yc")) -> dict:
    if not _lock.acquire(blocking=False):
        return {"error": "pipeline already running"}
    state.update(running=True, started_at=datetime.now(timezone.utc).isoformat(), finished_at=None, error=None)
    report: dict = {}
    s = get_settings()
    try:
        if "discover" in stages:
            state["stage"] = "discover"
            with session_scope() as db:
                report["discover"] = discovery.discover(db, sources)

        if "research" in stages:
            state["stage"] = "research"
            done = errors = 0
            with session_scope() as db:
                ids = db.scalars(
                    select(Company.id).where(Company.status.in_([CompanyStatus.NEW, CompanyStatus.QUALIFIED]))
                    .order_by(_preferred_first(s), Company.funding_date.desc().nullslast(), Company.created_at.desc())
                    .limit(s.max_companies_to_process_per_run)
                ).all()
            for cid in ids:
                with session_scope() as db:
                    co = db.get(Company, cid)
                    try:
                        research.filter_and_research(db, co)
                        done += 1
                    except Exception as e:
                        db.rollback()
                        co = db.get(Company, cid)
                        co.status, co.error = CompanyStatus.ERROR, f"research failed: {e}"[:1000]
                        errors += 1
                        log.exception("research failed for %s", cid)
            report["research"] = {"processed": done, "errors": errors}

        if "contacts" in stages:
            state["stage"] = "contacts"
            found = 0
            with session_scope() as db:
                ids = db.scalars(select(Company.id).where(Company.status == CompanyStatus.RESEARCHED)).all()
            for cid in ids:
                with session_scope() as db:
                    try:
                        found += len(contacts_svc.find_contacts(db, db.get(Company, cid)))
                    except Exception as e:
                        db.rollback()
                        co = db.get(Company, cid)
                        co.error = f"contact lookup failed: {e}"[:1000]
                        log.exception("contacts failed for %s", cid)
            report["contacts"] = {"companies": len(ids), "contacts_found": found}

        if "drafts" in stages:
            state["stage"] = "drafts"
            n = 0
            with session_scope() as db:
                ids = db.scalars(
                    select(Contact.id).where(
                        Contact.status == ContactStatus.NEW,
                        ~select(Draft.id).where(Draft.contact_id == Contact.id).exists(),
                    )
                ).all()
            for cid in ids:
                with session_scope() as db:
                    try:
                        if drafting.draft_initial(db, db.get(Contact, cid)):
                            n += 1
                    except Exception:
                        db.rollback()
                        log.exception("draft failed for contact %s", cid)
            report["drafts"] = {"created": n}
    except Exception as e:
        log.exception("pipeline failed")
        state["error"] = str(e)
        report["error"] = str(e)
    finally:
        state.update(running=False, stage=None, finished_at=datetime.now(timezone.utc).isoformat(), report=report)
        _lock.release()
    return report


def run_followups() -> dict:
    n = 0
    with session_scope() as db:
        for sent in drafting.followup_due(db):
            try:
                if drafting.draft_followup(db, sent):
                    n += 1
            except Exception:
                db.rollback()
                log.exception("follow-up draft failed for email %s", sent.id)
    return {"followup_drafts": n}
