from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal

from fastapi.exceptions import RequestValidationError
from sqlalchemy import select
from sqlalchemy.exc import InterfaceError, OperationalError
from sqlalchemy.orm import Session

from app.core.auth_store import (
    AuthStore,
    AuthStoreUnavailableError,
    OrgEntry,
    entry_for_org,
    store_unavailable_error,
)
from app.core.limiter import Limits, next_month_start
from app.core.usage_read import UsageCounter
from app.models import Plan
from app.models.usage import UsageHourly
from app.services import org_service, plan_service

log = logging.getLogger(__name__)

Granularity = Literal["hour", "day"]
# usage_hourly is kept 13 months (D-15); keep responses bounded.
MAX_SPAN: dict[str, timedelta] = {"hour": timedelta(days=31), "day": timedelta(days=400)}


@dataclass(frozen=True)
class Window:
    start: datetime  # inclusive, aligned to the granularity, UTC
    end: datetime  # exclusive
    granularity: Granularity


@dataclass(frozen=True)
class SeriesPoint:
    start: datetime
    count: int


@dataclass(frozen=True)
class UsageReport:
    org_id: uuid.UUID
    plan_id: uuid.UUID
    plan_name: str | None  # None when Postgres is unreachable
    period_start: datetime
    period_end: datetime
    quota: int
    used: int
    remaining: int
    granularity: Granularity
    series: list[SeriesPoint] | None  # None when Postgres is unreachable
    as_of: datetime


def _as_utc(dt: datetime) -> datetime:
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def _step(granularity: Granularity) -> timedelta:
    return timedelta(hours=1) if granularity == "hour" else timedelta(days=1)


def _floor(dt: datetime, granularity: Granularity) -> datetime:
    dt = _as_utc(dt)
    if granularity == "hour":
        return dt.replace(minute=0, second=0, microsecond=0)
    return dt.replace(hour=0, minute=0, second=0, microsecond=0)


def _ceil(dt: datetime, granularity: Granularity) -> datetime:
    floored = _floor(dt, granularity)
    return floored if floored == _as_utc(dt) else floored + _step(granularity)


def _invalid(field: str, message: str, value: object) -> RequestValidationError:
    # Goes through the existing validation_error handler (422), same body shape as pydantic errors.
    return RequestValidationError(
        [{"type": "value_error", "loc": ("query", field), "msg": message, "input": value}]
    )


def resolve_window(
    *,
    now: datetime,
    start: datetime | None,
    end: datetime | None,
    granularity: Granularity,
) -> Window:
    """Defaults: current UTC month up to and including the current bucket."""
    lo = _floor(start, granularity) if start else datetime(now.year, now.month, 1, tzinfo=UTC)
    hi = _ceil(end, granularity) if end else _floor(now, granularity) + _step(granularity)
    if lo >= hi:
        raise _invalid("to", "'to' must be after 'from'", end)
    if hi - lo > MAX_SPAN[granularity]:
        days = MAX_SPAN[granularity].days
        raise _invalid("to", f"range exceeds {days} days for granularity={granularity}", end)
    return Window(start=lo, end=hi, granularity=granularity)


def usage_series(db: Session, org_id: uuid.UUID, window: Window) -> list[SeriesPoint]:
    """Zero-filled series from usage_hourly. Days are summed from hours (UTC)."""
    rows = db.execute(
        select(UsageHourly.hour, UsageHourly.count).where(
            UsageHourly.org_id == org_id,
            UsageHourly.hour >= window.start,
            UsageHourly.hour < window.end,
        )
    ).all()
    totals: dict[datetime, int] = {}
    for hour, count in rows:
        bucket = _floor(hour, window.granularity)
        totals[bucket] = totals.get(bucket, 0) + int(count)

    step = _step(window.granularity)
    points: list[SeriesPoint] = []
    cursor = window.start
    while cursor < window.end:
        points.append(SeriesPoint(start=cursor, count=totals.get(cursor, 0)))
        cursor += step
    return points


def resolve_org_entry(db: Session, store: AuthStore, org_id: uuid.UUID) -> OrgEntry:
    """Operator path: the org must exist in Postgres; limits are what Redis enforces."""
    org = org_service.get_org(db, org_id)  # 404 org_not_found
    try:
        entry = store.get_org(org_id)
    except AuthStoreUnavailableError as exc:
        raise store_unavailable_error() from exc
    if entry is not None:
        return entry
    # Redis entry missing (not repaired yet): fall back to the source of truth.
    return entry_for_org(org, plan_service.get_plan(db, org.plan_id))


def build_report(
    db: Session,
    counter: UsageCounter,
    *,
    org_id: uuid.UUID,
    plan_id: uuid.UUID,
    limits: Limits,
    now: datetime,
    window: Window,
) -> UsageReport:
    used = counter.month_used(org_id, now)  # LimiterUnavailableError -> caller returns 503

    plan_name: str | None = None
    series: list[SeriesPoint] | None = None
    try:  # Postgres down must not take the live quota numbers with it (D-09 spirit)
        plan = db.get(Plan, plan_id)
        plan_name = plan.name if plan is not None else None
        series = usage_series(db, org_id, window)
    except (OperationalError, InterfaceError):
        log.warning("postgres unavailable: serving live quota without series")

    return UsageReport(
        org_id=org_id,
        plan_id=plan_id,
        plan_name=plan_name,
        period_start=datetime(now.year, now.month, 1, tzinfo=UTC),
        period_end=next_month_start(now),
        quota=limits.monthly_quota,
        used=used,
        remaining=max(0, limits.monthly_quota - used),
        granularity=window.granularity,
        series=series,
        as_of=now,
    )
