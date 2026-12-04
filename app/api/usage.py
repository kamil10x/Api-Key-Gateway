# app/api/usage.py
from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Query, Response
from sqlalchemy.orm import Session

from app.core.auth_store import AuthStore, get_auth_store
from app.core.errors import ServiceUnavailableError
from app.core.limiter import LimiterUnavailableError
from app.core.usage_auth import UsageScope, usage_scope
from app.core.usage_read import UsageCounter, get_usage_counter
from app.data.db import get_db
from app.schemas.usage import PeriodRead, SeriesPointRead, UsageRead
from app.services import usage_service
from app.services.usage_service import Granularity, UsageReport

# Not admitted: reading usage never costs quota or a rate token (FR-12, D-03).
router = APIRouter(tags=["usage"])

DbSession = Annotated[Session, Depends(get_db)]
StoreDep = Annotated[AuthStore, Depends(get_auth_store)]


def get_now() -> datetime:
    return datetime.now(UTC)


def _to_read(report: UsageReport) -> UsageRead:
    return UsageRead(
        org_id=report.org_id,
        plan_id=report.plan_id,
        plan=report.plan_name,
        period=PeriodRead(start=report.period_start, end=report.period_end),
        quota=report.quota,
        used=report.used,
        remaining=report.remaining,
        granularity=report.granularity,
        series=(
            None
            if report.series is None
            else [SeriesPointRead(start=p.start, count=p.count) for p in report.series]
        ),
        as_of=report.as_of,
    )


@router.get("/usage", response_model=UsageRead)
def get_usage(
    scope: Annotated[UsageScope, Depends(usage_scope)],
    db: DbSession,
    store: StoreDep,
    counter: Annotated[UsageCounter, Depends(get_usage_counter)],
    now: Annotated[datetime, Depends(get_now)],
    response: Response,
    start: Annotated[datetime | None, Query(alias="from")] = None,
    end: Annotated[datetime | None, Query(alias="to")] = None,
    granularity: Annotated[Granularity, Query()] = "hour",
) -> UsageRead:
    window = usage_service.resolve_window(now=now, start=start, end=end, granularity=granularity)
    if scope.plan_id is None or scope.limits is None:  # operator path
        entry = usage_service.resolve_org_entry(db, store, scope.org_id)
        plan_id, limits = entry.plan_id, entry.limits
    else:
        plan_id, limits = scope.plan_id, scope.limits

    try:
        report = usage_service.build_report(
            db,
            counter,
            org_id=scope.org_id,
            plan_id=plan_id,
            limits=limits,
            now=now,
            window=window,
        )
    except LimiterUnavailableError as exc:
        raise ServiceUnavailableError(
            "service_unavailable",
            "Usage counters unavailable, retry shortly",
            headers={"Retry-After": "1"},
        ) from exc
    response.headers["Cache-Control"] = "no-store"
    return _to_read(report)
