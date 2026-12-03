"""Counter and auth-state rebuild after a Redis wipe, and the periodic repair (DESIGN section 14).

Postgres is the source of truth; every Redis structure here is derived state.
"""

from __future__ import annotations

import logging
import time
import uuid
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.core.auth_store import (
    KeyEntry,
    OrgEntry,
    entry_for_key,
    entry_for_org,
    key_fields,
    key_name,
    org_fields,
    org_name,
    queue_key,
    queue_org,
)
from app.core.limiter import (
    EPOCH_KEY,
    STREAM_KEY,
    counter_key,
    counter_ttl_seconds,
    month_label,
    next_month_start,
)
from app.data.redis_client import RedisClient
from app.models import ApiKey, Org, Plan
from app.models.usage import UsageHourly

log = logging.getLogger(__name__)

LOCK_KEY = "meta:rebuild-lock"
_LOCK_TTL_S = 60


def _utcnow() -> datetime:
    return datetime.now(UTC)


@dataclass(frozen=True)
class AuthSyncResult:
    keys: int
    orgs: int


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

    def _desired(self, now: datetime) -> tuple[dict[str, KeyEntry], dict[uuid.UUID, OrgEntry]]:
        """What Redis should hold: every usable key, and every org with its plan limits."""
        usable = select(ApiKey).where(
            ApiKey.revoked_at.is_(None),
            or_(ApiKey.expires_at.is_(None), ApiKey.expires_at > now),
        )
        with self._sf() as session:
            orgs = {
                org.id: entry_for_org(org, plan)
                for org, plan in session.execute(
                    select(Org, Plan).join(Plan, Org.plan_id == Plan.id)
                )
            }
            keys = {key.prefix: entry_for_key(key) for key in session.scalars(usable)}
        return keys, orgs

    # ---- rebuild after data loss ---------------------------------------------------

    def ensure_epoch(self) -> int | None:
        """Rebuild Redis if it lost its data.

        Returns the number of counters rebuilt, or None if nothing had to be done.
        Counters, key entries, org entries and the epoch marker are written in one MULTI,
        so the service is never 'ready' with half a rebuild. Until then admit() and the
        auth lookup answer not-ready (503).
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
            keys, orgs = self._desired(now)
            month, ttl = month_label(now), counter_ttl_seconds(now)
            pipe = self._r.pipeline(transaction=True)
            for key_entry in keys.values():
                queue_key(pipe, key_entry)
            for org_entry in orgs.values():
                queue_org(pipe, org_entry)
            for org_id, total in totals.items():
                pipe.set(counter_key(org_id, month), total, ex=ttl)
            pipe.set(EPOCH_KEY, now.isoformat())
            pipe.execute()
            log.info("rebuilt %d keys, %d orgs, %d counters", len(keys), len(orgs), len(totals))
            return len(totals)
        finally:
            if self._r.get(LOCK_KEY) == token:
                self._r.delete(LOCK_KEY)

    # ---- auth-state sync -----------------------------------------------------------

    def _scan_hashes(self, pattern: str) -> dict[str, dict[str, str]]:
        names = sorted(str(k) for k in self._r.scan_iter(match=pattern, count=500))
        found: dict[str, dict[str, str]] = {}
        for i in range(0, len(names), 500):
            chunk = names[i : i + 500]
            pipe = self._r.pipeline(transaction=False)
            for name in chunk:
                pipe.hgetall(name)
            results: Any = pipe.execute()
            found.update({n: f for n, f in zip(chunk, results, strict=True) if f})
        return found

    def sync_auth_state(self) -> AuthSyncResult:
        """Make Redis' key and org entries match Postgres. Returns how many were repaired.

        Order matters: Redis is scanned BEFORE Postgres is read, so an entry written to
        Redis after the scan (its Postgres commit came first) cannot look stale. Each
        repair re-reads the row under a row lock, so it cannot resurrect a key that a
        concurrent revoke is deleting.
        """
        redis_keys = self._scan_hashes("key:*")
        redis_orgs = self._scan_hashes("org:*")
        keys, orgs = self._desired(self._clock())

        key_todo = {p for p, e in keys.items() if key_fields(e) != redis_keys.get(key_name(p))}
        key_todo |= {n.removeprefix("key:") for n in redis_keys} - set(keys)

        org_todo = {o for o, e in orgs.items() if org_fields(e) != redis_orgs.get(org_name(o))}
        for name in redis_orgs:
            try:
                org_id = uuid.UUID(name.removeprefix("org:"))
            except ValueError:
                continue
            if org_id not in orgs:
                org_todo.add(org_id)

        for prefix in sorted(key_todo):
            self._repair_key(prefix)
        for org_id in sorted(org_todo, key=str):
            self._repair_org(org_id)
        return AuthSyncResult(keys=len(key_todo), orgs=len(org_todo))

    def _repair_key(self, prefix: str) -> None:
        with self._sf() as session, session.begin():
            key = session.execute(
                select(ApiKey).where(ApiKey.prefix == prefix).with_for_update()
            ).scalar_one_or_none()
            if key is None or not key.is_usable(self._clock()):
                log.warning("removing stale auth entry for key prefix %s", prefix)
                self._r.delete(key_name(prefix))
                return
            log.warning("repairing auth entry for key prefix %s", prefix)
            pipe = self._r.pipeline(transaction=True)
            queue_key(pipe, entry_for_key(key))
            pipe.execute()

    def _repair_org(self, org_id: uuid.UUID) -> None:
        with self._sf() as session, session.begin():
            org = session.execute(
                select(Org).where(Org.id == org_id).with_for_update()
            ).scalar_one_or_none()
            plan = session.get(Plan, org.plan_id) if org is not None else None
            if org is None or plan is None:
                log.warning("removing stale org entry %s", org_id)
                self._r.delete(org_name(org_id))
                return
            log.warning("repairing org entry %s", org_id)
            pipe = self._r.pipeline(transaction=True)
            queue_org(pipe, entry_for_org(org, plan))
            pipe.execute()

    # ---- counter reconcile ---------------------------------------------------------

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
