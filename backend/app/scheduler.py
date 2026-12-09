"""APScheduler jobs (in-process; run the API with a single worker)."""

import logging

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger

from app.config import get_settings
from app.db import session_scope
from app.gmail import GmailNotConfigured
from app.pipeline import run_followups, run_pipeline
from app.services.replies import poll_replies
from app.services.sending import send_tick

log = logging.getLogger(__name__)
_scheduler: BackgroundScheduler | None = None


def _send_job():
    try:
        with session_scope() as db:
            res = send_tick(db)
            if res.get("sent"):
                log.info("send tick: %s", res)
    except GmailNotConfigured:
        pass
    except Exception:
        log.exception("send tick failed")


def _reply_job():
    try:
        with session_scope() as db:
            poll_replies(db)
    except GmailNotConfigured:
        pass
    except Exception:
        log.exception("reply poll failed")


def _followup_job():
    try:
        log.info("follow-ups: %s", run_followups())
    except Exception:
        log.exception("follow-up job failed")


def start() -> BackgroundScheduler:
    global _scheduler
    tz = get_settings().timezone
    _scheduler = BackgroundScheduler(timezone=tz, job_defaults={"coalesce": True, "max_instances": 1})
    _scheduler.add_job(run_pipeline, CronTrigger(day_of_week="mon", hour=8, minute=0, timezone=tz),
                       id="weekly_pipeline", misfire_grace_time=6 * 3600)
    _scheduler.add_job(_send_job, IntervalTrigger(minutes=2), id="send_queue")
    _scheduler.add_job(_reply_job, IntervalTrigger(minutes=20), id="reply_poll")
    _scheduler.add_job(_followup_job, CronTrigger(hour=9, minute=30, timezone=tz), id="followups")
    _scheduler.start()
    log.info("scheduler started")
    return _scheduler


def shutdown() -> None:
    if _scheduler:
        _scheduler.shutdown(wait=False)


def jobs() -> list[dict]:
    if not _scheduler:
        return []
    return [{"id": j.id, "next_run": j.next_run_time.isoformat() if j.next_run_time else None}
            for j in _scheduler.get_jobs()]
