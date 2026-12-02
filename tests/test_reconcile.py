"""Counter rebuild after a Redis wipe, and reconcile (D17, DESIGN section 14)."""

import uuid
from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy.orm import Session, sessionmaker

from app.core.limiter import (
    EPOCH_KEY,
    STREAM_KEY,
    Limiter,
    LimiterUnavailableError,
    Limits,
    counter_key,
    month_label,
)
from app.data.redis_client import RedisClient
from app.models import UsageHourly
from app.worker.reconcile import Reconciler
from app.worker.usage import UsageWorker

pytestmark = pytest.mark.integration

NOW = datetime(2026, 12, 15, 12, 30, tzinfo=UTC)
MONTH = month_label(NOW)
ROOMY = Limits(rate_per_second=1000, burst=1000, monthly_quota=1000)


def seed(sf: sessionmaker[Session], org: uuid.UUID, hour: datetime, count: int) -> None:
    with sf() as session, session.begin():
        session.add(UsageHourly(org_id=org, hour=hour, count=count))


def counter(r: RedisClient, org: uuid.UUID) -> int | None:
    value: Any = r.get(counter_key(org, MONTH))
    return None if value is None else int(value)


def make_rec(r: RedisClient, sf: sessionmaker[Session], **kwargs: Any) -> Reconciler:
    opts: dict[str, Any] = {
        "clock": lambda: NOW,
        "sleep": lambda _: None,
        "settle_s": 0,
        **kwargs,
    }
    return Reconciler(r, sf, **opts)


def xadd_event(r: RedisClient, kind: str, org: uuid.UUID) -> None:
    r.xadd(STREAM_KEY, {"kind": kind, "org_id": str(org), "request_id": "x"})


# ---- rebuild ------------------------------------------------------------------------


def test_rebuild_sets_counters_from_postgres_and_epoch(
    redis_client: RedisClient, session_factory: sessionmaker[Session]
) -> None:
    a, b = uuid.uuid4(), uuid.uuid4()
    seed(session_factory, a, datetime(2026, 12, 1, 10, tzinfo=UTC), 3)
    seed(session_factory, a, datetime(2026, 12, 14, 9, tzinfo=UTC), 4)
    seed(session_factory, a, datetime(2026, 11, 30, 23, tzinfo=UTC), 5)  # last month: ignored
    seed(session_factory, b, datetime(2026, 12, 2, 8, tzinfo=UTC), 2)
    redis_client.delete(EPOCH_KEY)

    rec = make_rec(redis_client, session_factory)
    assert rec.ensure_epoch() == 2
    assert counter(redis_client, a) == 7
    assert counter(redis_client, b) == 2
    assert redis_client.exists(EPOCH_KEY)
    assert rec.ensure_epoch() is None  # already ready: nothing to do


def test_admit_fails_closed_without_epoch(redis_client: RedisClient) -> None:
    redis_client.delete(EPOCH_KEY)
    with pytest.raises(LimiterUnavailableError):
        Limiter(redis_client).admit(
            org_id=uuid.uuid4(),
            key_id=uuid.uuid4(),
            limits=ROOMY,
            request_id="req-00000001",
            use_idem=True,
        )


def test_redis_wipe_rebuild(
    redis_client: RedisClient, session_factory: sessionmaker[Session]
) -> None:
    org, key = uuid.uuid4(), uuid.uuid4()
    limiter = Limiter(redis_client)
    quota = Limits(rate_per_second=1000, burst=1000, monthly_quota=8)

    def admit(request_id: str) -> str:
        return limiter.admit(
            org_id=org, key_id=key, limits=quota, request_id=request_id, use_idem=True
        ).reason

    assert [admit(f"req-before-{i}") for i in range(5)] == ["ok"] * 5
    worker = UsageWorker(redis_client, session_factory, block_ms=0)
    worker.ensure_group()
    assert worker.run_once() == 5  # usage flushed to Postgres

    redis_client.flushdb()  # the wipe: counters, stream, epoch all gone
    with pytest.raises(LimiterUnavailableError):
        admit("req-during-wipe")

    assert Reconciler(redis_client, session_factory).ensure_epoch() == 1
    # 5 of 8 were already used, so only 3 more fit: no fresh quota after the wipe.
    assert [admit(f"req-after-{i}") for i in range(5)] == ["ok"] * 3 + ["quota_exceeded"] * 2


# ---- reconcile ----------------------------------------------------------------------


def test_no_drift_when_unflushed_admits_explain_the_counter(
    redis_client: RedisClient, session_factory: sessionmaker[Session]
) -> None:
    org = uuid.uuid4()
    seed(session_factory, org, datetime(2026, 12, 3, 9, tzinfo=UTC), 5)
    redis_client.set(counter_key(org, MONTH), 7)
    xadd_event(redis_client, "admit", org)
    xadd_event(redis_client, "admit", org)
    assert make_rec(redis_client, session_factory).reconcile_once() == {}
    assert counter(redis_client, org) == 7


def test_no_drift_when_an_unflushed_void_explains_the_counter(
    redis_client: RedisClient, session_factory: sessionmaker[Session]
) -> None:
    org = uuid.uuid4()
    seed(session_factory, org, datetime(2026, 12, 3, 9, tzinfo=UTC), 5)
    redis_client.set(counter_key(org, MONTH), 4)
    xadd_event(redis_client, "void", org)
    assert make_rec(redis_client, session_factory).reconcile_once() == {}
    assert counter(redis_client, org) == 4


def test_counter_ahead_of_postgres_is_corrected_down(
    redis_client: RedisClient, session_factory: sessionmaker[Session]
) -> None:
    org = uuid.uuid4()
    seed(session_factory, org, datetime(2026, 12, 3, 9, tzinfo=UTC), 5)
    redis_client.set(counter_key(org, MONTH), 8)
    assert make_rec(redis_client, session_factory).reconcile_once() == {org: 3}
    assert counter(redis_client, org) == 5


def test_missing_counter_is_recreated_with_a_ttl(
    redis_client: RedisClient, session_factory: sessionmaker[Session]
) -> None:
    org = uuid.uuid4()
    seed(session_factory, org, datetime(2026, 12, 3, 9, tzinfo=UTC), 5)
    assert make_rec(redis_client, session_factory).reconcile_once() == {org: -5}
    assert counter(redis_client, org) == 5
    assert int(str(redis_client.ttl(counter_key(org, MONTH)))) > 0


def test_transient_drift_is_not_corrected(
    redis_client: RedisClient, session_factory: sessionmaker[Session]
) -> None:
    org = uuid.uuid4()
    seed(session_factory, org, datetime(2026, 12, 3, 9, tzinfo=UTC), 5)
    redis_client.set(counter_key(org, MONTH), 8)

    def settle(_: float) -> None:  # the "drift" disappears between the two passes
        redis_client.set(counter_key(org, MONTH), 5)

    rec = make_rec(redis_client, session_factory, sleep=settle)
    assert rec.reconcile_once() == {}
    assert counter(redis_client, org) == 5


def test_large_backlog_skips_the_round(
    redis_client: RedisClient, session_factory: sessionmaker[Session]
) -> None:
    org = uuid.uuid4()
    seed(session_factory, org, datetime(2026, 12, 3, 9, tzinfo=UTC), 5)
    redis_client.set(counter_key(org, MONTH), 8)
    for _ in range(3):
        xadd_event(redis_client, "admit", org)
    rec = make_rec(redis_client, session_factory, stream_scan_limit=3)
    assert rec.reconcile_once() == {}
    assert counter(redis_client, org) == 8
