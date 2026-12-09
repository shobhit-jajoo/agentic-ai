"""Monthly free-tier quota accounting for third-party APIs."""

from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.models import ApiUsage


def _period() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m")


def limits() -> dict[tuple[str, str], int]:
    s = get_settings()
    return {
        ("hunter", "search"): s.hunter_monthly_searches,
        ("hunter", "verify"): s.hunter_monthly_verifications,
        ("apollo", "match"): s.apollo_monthly_credits,
    }


def _row(db: Session, provider: str, op: str) -> ApiUsage:
    row = db.scalar(
        select(ApiUsage).where(
            ApiUsage.provider == provider, ApiUsage.operation == op, ApiUsage.period == _period()
        )
    )
    if row is None:
        row = ApiUsage(provider=provider, operation=op, period=_period(), count=0)
        db.add(row)
        db.flush()
    return row


def remaining(db: Session, provider: str, op: str) -> int:
    row = _row(db, provider, op)
    if row.disabled_reason:
        return 0
    return max(0, limits().get((provider, op), 0) - row.count)


def consume(db: Session, provider: str, op: str, n: int = 1) -> None:
    _row(db, provider, op).count += n
    db.flush()


def disable(db: Session, provider: str, op: str, reason: str) -> None:
    """E.g. the free plan rejected the endpoint: stop calling it this month."""
    _row(db, provider, op).disabled_reason = reason[:500]
    db.flush()


def usage_report(db: Session) -> list[dict]:
    out = []
    for (provider, op), limit in limits().items():
        row = _row(db, provider, op)
        out.append(
            {"provider": provider, "operation": op, "used": row.count, "limit": limit,
             "disabled_reason": row.disabled_reason, "period": row.period}
        )
    return out
