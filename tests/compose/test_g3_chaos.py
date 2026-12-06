"""G-3 chaos + usage-accuracy tests against the running Compose stack through nginx."""

from __future__ import annotations

import os
import subprocess
import threading
import time
from collections import Counter
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest

from tests.compose.conftest import Tenant

pytestmark = pytest.mark.compose

PG_USER = os.environ.get("POSTGRES_USER", "quota")
PG_DB = os.environ.get("POSTGRES_DB", "quota")


def _compose(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["docker", "compose", *args],
        capture_output=True,
        text=True,
        check=True,
    )


def _psql(sql: str) -> str:
    return _compose(
        "exec", "-T", "postgres", "psql", "-U", PG_USER, "-d", PG_DB, "-tAc", sql
    ).stdout.strip()


def _pg_usage(org_id: str) -> tuple[int, int]:
    """Return (non-voided usage_events count, SUM(usage_hourly.count)) for org_id."""
    events = int(
        _psql(f"SELECT COUNT(*) FROM usage_events WHERE org_id = '{org_id}' AND voided_at IS NULL")
    )
    hourly = int(
        _psql(f"SELECT COALESCE(SUM(count), 0) FROM usage_hourly WHERE org_id = '{org_id}'")
    )
    return events, hourly


def _wait_ready(http: httpx.Client, timeout_s: float = 30.0) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            if http.get("/readyz").status_code == 200:
                return
        except httpx.HTTPError:
            pass
        time.sleep(0.25)
    raise AssertionError(f"/readyz did not return 200 within {timeout_s}s")


def _wait_pg_flushed(org_id: str, min_count: int, timeout_s: float = 20.0) -> tuple[int, int]:
    """Wait until Postgres usage_hourly and usage_events have flushed at least min_count."""
    deadline = time.monotonic() + timeout_s
    last = (0, 0)
    while time.monotonic() < deadline:
        try:
            events, hourly = _pg_usage(org_id)
            last = (events, hourly)
            if events >= min_count and hourly >= min_count and events == hourly:
                return events, hourly
        except subprocess.CalledProcessError:
            pass
        time.sleep(0.25)
    msg = f"Postgres did not flush to >= {min_count} within {timeout_s}s (last={last})"
    raise AssertionError(msg)


def _fire_quotes(http: httpx.Client, api_key: str, count: int, workers: int = 10) -> Counter[int]:
    headers = {"Authorization": f"Bearer {api_key}"}

    def _one(_: int) -> int:
        try:
            return http.get("/v1/quote", headers=headers).status_code
        except httpx.HTTPError:
            return 0

    with ThreadPoolExecutor(max_workers=workers) as pool:
        return Counter(pool.map(_one, range(count)))


def _assert_g3_invariants(org_id: str, quota: int, seen: Counter[int]) -> None:
    total_200 = seen[200]
    lost = sum(seen[c] for c in (0, 502, 503, 504))
    assert total_200 <= quota, f"Exceeded quota: {total_200} > {quota}"
    assert quota - lost <= total_200, f"Silent drop: {total_200} < {quota} - {lost}"
    assert seen[500] == 0, f"Unexpected 500s: {seen}"

    events, hourly = _wait_pg_flushed(org_id, min_count=total_200)
    assert events == hourly, f"usage_events ({events}) != usage_hourly ({hourly})"
    assert total_200 <= hourly <= total_200 + lost, (
        f"Postgres usage ({hourly}) outside [{total_200}, {total_200 + lost}]"
    )


def test_g3_kill_app_instance_under_load(
    http: httpx.Client, make_tenant: Callable[..., Tenant]
) -> None:
    quota = 50
    tenant = make_tenant(quota=quota, rate=1000, burst=1000)

    def _kill() -> None:
        time.sleep(0.05)
        _compose("kill", "app1")

    t = threading.Thread(target=_kill, daemon=True)
    try:
        t.start()
        during = _fire_quotes(http, tenant.api_key, count=quota + 30, workers=12)
        t.join(timeout=15)
        after = _fire_quotes(http, tenant.api_key, count=20, workers=8)
        seen = during + after
        print(f"\n[kill app1] during={dict(during)} after={dict(after)}")
        _assert_g3_invariants(tenant.org_id, quota, seen)
    finally:
        _compose("start", "app1")
        _wait_ready(http)


def test_g3_redis_restart_under_load(
    http: httpx.Client, make_tenant: Callable[..., Tenant]
) -> None:
    quota = 40
    pre_used = 15
    tenant = make_tenant(quota=quota, rate=1000, burst=1000)

    before = _fire_quotes(http, tenant.api_key, count=pre_used, workers=5)
    assert before[200] == pre_used

    during: Counter[int] = Counter()
    stop = threading.Event()
    headers = {"Authorization": f"Bearer {tenant.api_key}"}

    def _keep_firing() -> None:
        while not stop.is_set():
            try:
                code = http.get("/v1/quote", headers=headers).status_code
            except httpx.HTTPError:
                code = 0
            during[code] += 1
            time.sleep(0.02)

    loader = threading.Thread(target=_keep_firing, daemon=True)
    loader.start()
    try:
        _compose("restart", "redis")
    finally:
        stop.set()
        loader.join(timeout=10)

    _wait_ready(http)
    after = _fire_quotes(http, tenant.api_key, count=quota, workers=8)

    seen = before + during + after
    print(f"\n[redis restart] before={dict(before)} during={dict(during)} after={dict(after)}")
    downtime_errors = sum(during[c] for c in (0, 502, 503, 504))
    assert downtime_errors >= 1, f"Expected fail-closed 503/drop during Redis restart, got {during}"
    _assert_g3_invariants(tenant.org_id, quota, seen)


def test_g3_redis_wipe_under_load(http: httpx.Client, make_tenant: Callable[..., Tenant]) -> None:
    quota = 40
    pre_used = 15
    tenant = make_tenant(quota=quota, rate=1000, burst=1000)

    before = _fire_quotes(http, tenant.api_key, count=pre_used, workers=5)
    assert before[200] == pre_used
    _wait_pg_flushed(tenant.org_id, min_count=pre_used)

    _compose("exec", "-T", "redis", "redis-cli", "FLUSHALL")
    during = _fire_quotes(http, tenant.api_key, count=20, workers=6)
    _wait_ready(http, timeout_s=30.0)
    after = _fire_quotes(http, tenant.api_key, count=quota, workers=8)

    seen = before + during + after
    print(f"\n[redis wipe] before={dict(before)} during={dict(during)} after={dict(after)}")
    _assert_g3_invariants(tenant.org_id, quota, seen)


def test_g3_worker_kill_and_recovery(
    http: httpx.Client, make_tenant: Callable[..., Tenant]
) -> None:
    quota = 30
    tenant = make_tenant(quota=quota, rate=1000, burst=1000)
    try:
        _compose("kill", "worker")
        counts = _fire_quotes(http, tenant.api_key, count=quota + 10, workers=8)
        assert counts[200] == quota
    finally:
        _compose("start", "worker")

    events, hourly = _wait_pg_flushed(tenant.org_id, min_count=quota)
    print(f"\n[worker kill] counts={dict(counts)} pg=({events}, {hourly})")
    assert events == quota and hourly == quota


def test_g3_postgres_stop_buffering(http: httpx.Client, make_tenant: Callable[..., Tenant]) -> None:
    quota = 25
    tenant = make_tenant(quota=quota, rate=1000, burst=1000)
    try:
        _compose("stop", "postgres")
        counts = _fire_quotes(http, tenant.api_key, count=quota + 10, workers=8)
        assert counts[200] == quota, f"Traffic should continue via Redis while PG down: {counts}"
    finally:
        _compose("start", "postgres")
        time.sleep(2.0)

    events, hourly = _wait_pg_flushed(tenant.org_id, min_count=quota, timeout_s=30.0)
    print(f"\n[postgres stop] counts={dict(counts)} pg=({events}, {hourly})")
    assert events == quota and hourly == quota
