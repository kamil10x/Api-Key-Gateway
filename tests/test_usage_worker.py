"""Worker tests (G-3): idempotent redelivery, void rules, poison entries, crash recovery."""

import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy import create_engine, event, func, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.limiter import STREAM_KEY
from app.data.redis_client import RedisClient
from app.models import ApiKey, Base, Org, Plan, UsageEvent, UsageHourly, UsageVoidPending
from app.worker.usage import (
    DEAD_STREAM,
    GROUP,
    AdmitEvent,
    Event,
    UsageWorker,
    VoidEvent,
    apply_batch,
    as_utc,
    ms_to_dt,
)

HOUR10 = datetime(2026, 12, 1, 10, tzinfo=UTC)
HOUR11 = datetime(2026, 12, 1, 11, tzinfo=UTC)
BASE_MS = int(datetime(2026, 12, 1, 10, 15, tzinfo=UTC).timestamp() * 1000)
NEXT_HOUR_MS = BASE_MS + 3_600_000

ORG = uuid.uuid4()
KEY = uuid.uuid4()


def admit(n: int, *, ts_ms: int = BASE_MS, org: uuid.UUID = ORG) -> AdmitEvent:
    return AdmitEvent(f"{ts_ms}-{n}", org, KEY, f"req{n}", ms_to_dt(ts_ms))


def void(n: int, admit_id: str, *, ts_ms: int = BASE_MS + 5) -> VoidEvent:
    return VoidEvent(f"{ts_ms}-{n}", admit_id, ms_to_dt(ts_ms))


def apply(sf: sessionmaker[Session], *events: Event) -> None:
    with sf() as session, session.begin():
        apply_batch(session, list(events))


def hourly(sf: sessionmaker[Session]) -> dict[datetime, int]:
    with sf() as session:
        return {as_utc(r.hour): r.count for r in session.scalars(select(UsageHourly))}


def count_rows(sf: sessionmaker[Session], model: type[Base]) -> int:
    with sf() as session:
        return session.scalar(select(func.count()).select_from(model)) or 0


def is_voided(sf: sessionmaker[Session], stream_id: str) -> bool:
    with sf() as session:
        row = session.get(UsageEvent, stream_id)
        assert row is not None
        return row.voided_at is not None


# ---- apply_batch (SQLite, no Redis) -------------------------------------------------


def test_admits_are_stored_and_counted_per_hour(session_factory: sessionmaker[Session]) -> None:
    apply(session_factory, admit(1), admit(2), admit(3, ts_ms=NEXT_HOUR_MS))
    assert hourly(session_factory) == {HOUR10: 2, HOUR11: 1}
    assert count_rows(session_factory, UsageEvent) == 3


def test_worker_redelivery_idempotent(session_factory: sessionmaker[Session]) -> None:
    a1, a2 = admit(1), admit(2)
    batch: list[Event] = [a1, a2, void(3, a1.stream_id)]
    apply(session_factory, *batch)
    first = hourly(session_factory)
    apply(session_factory, *batch)  # same batch again
    assert hourly(session_factory) == first == {HOUR10: 1}
    assert count_rows(session_factory, UsageEvent) == 2
    assert count_rows(session_factory, UsageVoidPending) == 0
    assert is_voided(session_factory, a1.stream_id)


def test_void_decrements_once(session_factory: sessionmaker[Session]) -> None:
    a1 = admit(1)
    apply(session_factory, a1, admit(2))
    apply(session_factory, void(3, a1.stream_id))
    apply(session_factory, void(4, a1.stream_id, ts_ms=BASE_MS + 9))  # a second void, other id
    assert hourly(session_factory) == {HOUR10: 1}


def test_void_before_admit_is_not_lost(session_factory: sessionmaker[Session]) -> None:
    a1 = admit(1)
    v = void(2, a1.stream_id)
    apply(session_factory, v)
    apply(session_factory, v)  # redelivered void while the admit is still missing
    assert count_rows(session_factory, UsageVoidPending) == 1
    apply(session_factory, a1)
    assert sum(hourly(session_factory).values()) == 0
    assert is_voided(session_factory, a1.stream_id)
    assert count_rows(session_factory, UsageVoidPending) == 0


def test_admit_and_void_in_one_batch_net_zero(session_factory: sessionmaker[Session]) -> None:
    a1 = admit(1)
    apply(session_factory, a1, void(2, a1.stream_id))
    assert sum(hourly(session_factory).values()) == 0
    assert is_voided(session_factory, a1.stream_id)


# ---- UsageWorker (real Redis db 15 + SQLite) ----------------------------------------


def xadd_admit(r: RedisClient, n: int, *, ts_ms: int = BASE_MS, org: str = str(ORG)) -> str:
    return str(
        r.xadd(
            STREAM_KEY,
            {
                "kind": "admit",
                "request_id": f"req{n}",
                "org_id": org,
                "key_id": str(KEY),
                "ts_ms": str(ts_ms),
            },
        )
    )


def make_worker(r: RedisClient, sf: Any, **kwargs: Any) -> UsageWorker:
    worker = UsageWorker(r, sf, block_ms=0, **kwargs)
    worker.ensure_group()
    return worker


def pending(r: RedisClient) -> int:
    return int(r.xpending(STREAM_KEY, GROUP)["pending"])


@pytest.mark.integration
def test_worker_flushes_and_trims_the_stream(
    redis_client: RedisClient, session_factory: sessionmaker[Session]
) -> None:
    ids = [xadd_admit(redis_client, n) for n in range(5)]
    redis_client.xadd(
        STREAM_KEY,
        {"kind": "void", "admit_id": ids[0], "org_id": str(ORG), "request_id": "req0"},
    )
    worker = make_worker(redis_client, session_factory)
    assert worker.run_once() == 6
    assert redis_client.xlen(STREAM_KEY) == 0
    assert pending(redis_client) == 0
    assert hourly(session_factory) == {HOUR10: 4}
    assert count_rows(session_factory, UsageEvent) == 5


@pytest.mark.integration
def test_unacknowledged_entries_are_reclaimed(
    redis_client: RedisClient, session_factory: sessionmaker[Session]
) -> None:
    for n in range(3):
        xadd_admit(redis_client, n)
    crashed = make_worker(redis_client, session_factory, consumer="crashed")
    assert len(crashed._read_new()) == 3  # read, never acknowledged: simulates a crash
    assert pending(redis_client) == 3

    survivor = make_worker(redis_client, session_factory, consumer="survivor", claim_idle_ms=0)
    assert survivor.run_once() == 3
    assert pending(redis_client) == 0
    assert hourly(session_factory) == {HOUR10: 3}


@pytest.mark.integration
def test_malformed_entry_goes_to_dead_stream(
    redis_client: RedisClient, session_factory: sessionmaker[Session]
) -> None:
    xadd_admit(redis_client, 1)
    xadd_admit(redis_client, 2, org="not-a-uuid")
    make_worker(redis_client, session_factory).run_once()
    assert redis_client.xlen(DEAD_STREAM) == 1
    assert redis_client.xlen(STREAM_KEY) == 0
    assert hourly(session_factory) == {HOUR10: 1}


@pytest.mark.integration
def test_postgres_outage_leaves_entries_pending(redis_client: RedisClient) -> None:
    xadd_admit(redis_client, 1)
    xadd_admit(redis_client, 2)

    def down() -> Session:
        raise OperationalError("SELECT 1", None, Exception("database is down"))

    worker = make_worker(redis_client, down)
    with pytest.raises(OperationalError):
        worker.run_once()
    assert pending(redis_client) == 2
    assert redis_client.xlen(STREAM_KEY) == 2  # nothing trimmed


@pytest.fixture
def fk_session_factory() -> Iterator[sessionmaker[Session]]:
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )

    @event.listens_for(engine, "connect")
    def _enable_fk(dbapi_connection: Any, _record: object) -> None:
        dbapi_connection.execute("PRAGMA foreign_keys=ON")

    Base.metadata.create_all(engine)
    yield sessionmaker(engine, expire_on_commit=False)
    engine.dispose()


@pytest.mark.integration
def test_row_rejected_by_foreign_key_does_not_block_the_batch(
    redis_client: RedisClient, fk_session_factory: sessionmaker[Session]
) -> None:
    with fk_session_factory() as session, session.begin():
        plan = Plan(name="p", rate_limit_per_second=1, burst=1, monthly_quota=10)
        session.add(plan)
        session.flush()
        org = Org(name="o", plan_id=plan.id)
        session.add(org)
        session.flush()
        key = ApiKey(org_id=org.id, prefix="abc12345", key_hash="0" * 64)
        session.add(key)
        session.flush()
        good_org, good_key = org.id, key.id

    redis_client.xadd(
        STREAM_KEY,
        {
            "kind": "admit",
            "request_id": "ok",
            "org_id": str(good_org),
            "key_id": str(good_key),
            "ts_ms": str(BASE_MS),
        },
    )
    xadd_admit(redis_client, 2, org=str(uuid.uuid4()))  # unknown org: FK violation
    make_worker(redis_client, fk_session_factory).run_once()

    assert redis_client.xlen(DEAD_STREAM) == 1
    assert redis_client.xlen(STREAM_KEY) == 0
    assert count_rows(fk_session_factory, UsageEvent) == 1
