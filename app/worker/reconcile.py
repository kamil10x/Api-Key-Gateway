"""Counter rebuild after a Redis wipe, and the periodic reconcile (DESIGN section 14, D-11).

Postgres (usage_hourly) is the source of truth; the Redis counters are derived state.
"""

from __future__ import annotations

import logging
import time
import uuid
from collections import defaultdict
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.limiter import (
    EPOCH_KEY,
    STREAM_KEY,
    counter_key,
    counter_ttl_seconds,
    month_label,
    next_month_start,
)
from app.data.redis_client import RedisClient
from app.models.usage import UsageHourly

log = logging.getLogger(__name__)

LOCK_KEY = "meta:rebuild-lock"
_LOCK_TTL_S = 60


def _utcnow() -> datetime:
    return datetime.now(UTC)


class Reconciler:
    def __init__(
        self,
        client: RedisClient,
        session_factory: Callable[[], Session],
        *,
        clock: Callable[[], datetime] = _utcnow,
        sleep: Callable[[float], None] = time.sleep,
        settle_s: float = 2.0,
        tolerance: int = 0,
        stream_scan_limit: int = 10_000,
    ) -> None:
        self._r = client
        self._sf = session_factory
        self._clock = clock
        self._sleep = sleep
        self._settle_s = settle_s
        self._tolerance = tolerance
        self._scan_limit = stream_scan_limit

    # ---- Postgres side -------------------------------------------------------------

    def _flushed(self, now: datetime) -> dict[uuid.UUID, int]:
        """SUM(usage_hourly) for the current UTC month, per organization."""
        start = datetime(now.year, now.month, 1, tzinfo=UTC)
        stmt = (
            select(UsageHourly.org_id, func.sum(UsageHourly.count))
            .where(UsageHourly.hour >= start, UsageHourly.hour < next_month_start(now))
            .group_by(UsageHourly.org_id)
        )
        with self._sf() as session:
            return {org_id: int(total) for org_id, total in session.execute(stmt)}

    # ---- rebuild after data loss ---------------------------------------------------

    def ensure_epoch(self) -> int | None:
        """Rebuild the counters if Redis lost its data.

        Returns the number of counters rebuilt, or None if nothing had to be done.
        Counters and the epoch marker are written in one MULTI, so the service is never
        'ready' with half a rebuild. Until then admit() answers not_ready (503).
        """
        if self._r.exists(EPOCH_KEY):
            return None
        token = uuid.uuid4().hex
        if not self._r.set(LOCK_KEY, token, nx=True, ex=_LOCK_TTL_S):
            return None  # another worker is rebuilding
        try:
            if self._r.exists(EPOCH_KEY):
                return None
            now = self._clock()
            totals = self._flushed(now)
            month, ttl = month_label(now), counter_ttl_seconds(now)
            pipe = self._r.pipeline(transaction=True)
            for org_id, total in totals.items():
                pipe.set(counter_key(org_id, month), total, ex=ttl)
            pipe.set(EPOCH_KEY, now.isoformat())
            pipe.execute()
            return len(totals)
        finally:
            if self._r.get(LOCK_KEY) == token:
                self._r.delete(LOCK_KEY)

    # ---- reconcile -----------------------------------------------------------------

    def _scan_counters(self, month: str) -> set[uuid.UUID]:
        found: set[uuid.UUID] = set()
        for key in self._r.scan_iter(match=f"{{org:*}}:q:{month}", count=500):
            try:
                found.add(uuid.UUID(str(key).removeprefix("{org:").split("}", 1)[0]))
            except ValueError:
                continue
        return found

    def _measure(self, now: datetime) -> dict[uuid.UUID, int] | None:
        """drift = redis counter - (flushed + unflushed events still in the stream).

        None means the stream backlog is too large to judge, so skip this round.
        """
        month = month_label(now)
        orgs = sorted(set(self._flushed(now)) | self._scan_counters(month), key=str)

        # One MULTI: counters and stream are read at the same instant.
        pipe = self._r.pipeline(transaction=True)
        pipe.xrange(STREAM_KEY, "-", "+", count=self._scan_limit)
        for org_id in orgs:
            pipe.get(counter_key(org_id, month))
        res: Any = pipe.execute()
        entries = res[0]
        if len(entries) >= self._scan_limit:
            log.info("usage backlog too large, skipping reconcile")
            return None

        unflushed: defaultdict[uuid.UUID, int] = defaultdict(int)
        for _, fields in entries:
            try:
                org_id = uuid.UUID(fields["org_id"])
            except (KeyError, ValueError):
                continue
            if fields.get("kind") == "admit":
                unflushed[org_id] += 1
            elif fields.get("kind") == "void":
                unflushed[org_id] -= 1

        # Read after the snapshot: an event flushed in between makes Redis look behind.
        flushed = self._flushed(now)
        drift: dict[uuid.UUID, int] = {}
        for org_id, raw in zip(orgs, res[1:], strict=True):
            counter = 0 if raw is None else int(raw)
            d = counter - (flushed.get(org_id, 0) + unflushed.get(org_id, 0))
            if abs(d) > self._tolerance:
                drift[org_id] = d
        return drift

    def _correct(self, now: datetime, org_id: uuid.UUID, drift: int) -> None:
        key = counter_key(org_id, month_label(now))
        pipe = self._r.pipeline(transaction=True)
        pipe.incrby(key, -drift)  # relative, so concurrent admits are not lost
        pipe.expire(key, counter_ttl_seconds(now))
        if int(pipe.execute()[0]) < 0:
            self._r.set(key, 0, keepttl=True)  # counters never go below zero

    def reconcile_once(self) -> dict[uuid.UUID, int]:
        """Correct counters that drifted from Postgres. Returns {org: drift corrected}.

        A drift is acted on only if the same value shows up in two measurements
        `settle_s` apart, so in-flight flushes and admits are not mistaken for drift.
        """
        first = self._measure(self._clock())
        if not first:
            return {}
        self._sleep(self._settle_s)
        now = self._clock()
        second = self._measure(now)
        if second is None:
            return {}
        confirmed = {org_id: d for org_id, d in first.items() if second.get(org_id) == d}
        for org_id, d in confirmed.items():
            log.warning("counter drift for org %s: redis is %+d vs postgres; correcting", org_id, d)
            self._correct(now, org_id, d)
        return confirmed
