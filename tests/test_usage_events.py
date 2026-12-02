"""Real-Redis tests for the usage events written by admit.lua and void.lua (D-10)."""

import uuid
from collections.abc import Iterator
from typing import Any, cast
from urllib.parse import urlsplit, urlunsplit

import pytest
import redis

from app.core.config import settings
from app.core.limiter import EPOCH_KEY, STREAM_KEY, Admission, Limiter, Limits
from app.data.redis_client import RedisClient

pytestmark = pytest.mark.integration

ROOMY = Limits(rate_per_second=1000, burst=1000, monthly_quota=1000)


def _test_redis_url() -> str:
    parts = urlsplit(settings.redis_url)
    return urlunsplit((parts.scheme, parts.netloc, "/15", parts.query, parts.fragment))


@pytest.fixture
def r() -> Iterator[RedisClient]:
    test_url = _test_redis_url()
    # Guard: this fixture flushes the database, so only ever run it against db 15.
    assert test_url.rstrip("/").endswith("/15"), "refusing to flush a non-test Redis DB"
    client: RedisClient = redis.Redis.from_url(
        test_url,
        decode_responses=True,
        socket_timeout=settings.redis_timeout_seconds,
        socket_connect_timeout=settings.redis_timeout_seconds,
    )
    client.flushdb()
    client.set(EPOCH_KEY, "test")
    try:
        yield client
    finally:
        client.flushdb()
        client.close()


@pytest.fixture
def lim(r: RedisClient) -> Limiter:
    return Limiter(r)


def _xlen(r: RedisClient) -> int:
    return int(cast(Any, r.xlen(STREAM_KEY)))


def _entries(r: RedisClient) -> list[tuple[str, dict[str, str]]]:
    return cast(list[tuple[str, dict[str, str]]], r.xrange(STREAM_KEY))


def _kinds(r: RedisClient) -> list[str]:
    return [fields["kind"] for _, fields in _entries(r)]


def _counter(r: RedisClient, org: uuid.UUID, adm: Admission) -> int:
    return int(cast(Any, r.get(f"{{org:{org}}}:q:{adm.month}")) or 0)


def _admit(
    lim: Limiter,
    org: uuid.UUID,
    key: uuid.UUID,
    request_id: str,
    *,
    idem: bool = True,
    limits: Limits = ROOMY,
) -> Admission:
    return lim.admit(org_id=org, key_id=key, limits=limits, request_id=request_id, use_idem=idem)


def test_admit_appends_one_event_with_all_fields(r: RedisClient, lim: Limiter) -> None:
    org, key = uuid.uuid4(), uuid.uuid4()
    adm = _admit(lim, org, key, "req-0001-abcdef")
    assert adm.allowed and adm.reason == "ok"
    assert _xlen(r) == 1
    stream_id, fields = _entries(r)[0]
    assert stream_id == adm.stream_id
    assert fields["kind"] == "admit"
    assert fields["request_id"] == "req-0001-abcdef"
    assert fields["org_id"] == str(org)
    assert fields["key_id"] == str(key)
    assert fields["ts_ms"].isdigit()


def test_rejections_append_nothing(r: RedisClient, lim: Limiter) -> None:
    org, key = uuid.uuid4(), uuid.uuid4()
    tight = Limits(rate_per_second=0.001, burst=1, monthly_quota=100)
    assert _admit(lim, org, key, "req-a0000001", limits=tight).reason == "ok"
    assert _admit(lim, org, key, "req-a0000002", limits=tight).reason == "rate_limited"
    assert _xlen(r) == 1

    org2 = uuid.uuid4()
    one = Limits(rate_per_second=1000, burst=1000, monthly_quota=1)
    assert _admit(lim, org2, key, "req-b0000001", limits=one).reason == "ok"
    assert _admit(lim, org2, key, "req-b0000002", limits=one).reason == "quota_exceeded"
    assert _xlen(r) == 2


def test_replay_counts_once(r: RedisClient, lim: Limiter) -> None:
    org, key = uuid.uuid4(), uuid.uuid4()
    first = _admit(lim, org, key, "req-r0000001")
    second = _admit(lim, org, key, "req-r0000001")
    assert second.allowed and second.reason == "replay"
    assert _counter(r, org, first) == 1
    assert _xlen(r) == 1


def test_void_twice_decrements_once_and_appends_one_event(r: RedisClient, lim: Limiter) -> None:
    org, key = uuid.uuid4(), uuid.uuid4()
    adm = _admit(lim, org, key, "req-v0000001")
    assert lim.void(adm, org_id=org, request_id="req-v0000001") is True
    assert lim.void(adm, org_id=org, request_id="req-v0000001") is False
    assert _counter(r, org, adm) == 0
    assert _kinds(r) == ["admit", "void"]
    assert _entries(r)[1][1]["admit_id"] == adm.stream_id


def test_same_request_id_is_admitted_again_after_void(r: RedisClient, lim: Limiter) -> None:
    org, key = uuid.uuid4(), uuid.uuid4()
    first = _admit(lim, org, key, "req-x0000001")
    lim.void(first, org_id=org, request_id="req-x0000001")
    again = _admit(lim, org, key, "req-x0000001")
    assert again.reason == "ok"
    assert again.stream_id != first.stream_id
    assert _counter(r, org, again) == 1
    assert _kinds(r) == ["admit", "void", "admit"]


def test_no_request_id_means_no_marker(r: RedisClient, lim: Limiter) -> None:
    org, key = uuid.uuid4(), uuid.uuid4()
    a = _admit(lim, org, key, uuid.uuid4().hex, idem=False)
    b = _admit(lim, org, key, uuid.uuid4().hex, idem=False)
    assert a.reason == "ok" and b.reason == "ok"
    assert _counter(r, org, a) == 2
    assert _xlen(r) == 2
    assert cast(list[str], r.keys("*:idem:*")) == []


def test_void_of_a_rejection_is_a_noop(r: RedisClient, lim: Limiter) -> None:
    org, key = uuid.uuid4(), uuid.uuid4()
    tight = Limits(rate_per_second=0.001, burst=1, monthly_quota=100)
    _admit(lim, org, key, "req-n0000001", limits=tight)
    limited = _admit(lim, org, key, "req-n0000002", limits=tight)
    assert limited.reason == "rate_limited"
    assert lim.void(limited, org_id=org, request_id="req-n0000002") is False
    assert _xlen(r) == 1
