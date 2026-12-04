"""G-3 chaos tests against the running Docker Compose stack through nginx."""

from __future__ import annotations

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


def _compose(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["docker", "compose", *args],
        capture_output=True,
        text=True,
        check=True,
    )


def _wait_ready(http: httpx.Client, timeout_s: float = 30.0) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            r = http.get("/readyz")
            if r.status_code == 200:
                return
        except httpx.HTTPError:
            pass
        time.sleep(0.25)
    raise AssertionError(f"/readyz did not return 200 within {timeout_s}s")


def _wait_usage_flushed(
    http: httpx.Client, headers: dict[str, str], expected: int, timeout_s: float = 15.0
) -> None:
    """Wait until the worker has flushed at least `expected` events to Postgres."""
    deadline = time.monotonic() + timeout_s
    last_body: object = None
    while time.monotonic() < deadline:
        r = http.get("/usage", headers=headers)
        if r.status_code == 200:
            body = r.json()
            last_body = body
            # Support common field names (used / count / total / current_usage)
            used = (
                body.get("used")
                if "used" in body
                else body.get("count", body.get("total", body.get("current_usage", 0)))
            )
            if int(used) >= expected:
                return
        time.sleep(0.25)
    raise AssertionError(
        f"Usage did not flush to {expected} within {timeout_s}s (last={last_body})"
    )


def _fire_quotes(http: httpx.Client, api_key: str, count: int, workers: int = 10) -> Counter[int]:
    headers = {"Authorization": f"Bearer {api_key}"}

    def _one(_: int) -> int:
        try:
            return http.get("/v1/quote", headers=headers).status_code
        except httpx.HTTPError:
            return 0  # connection reset during container kill/restart

    with ThreadPoolExecutor(max_workers=workers) as pool:
        return Counter(pool.map(_one, range(count)))


def test_g3_kill_app_instance_under_load(
    http: httpx.Client, make_tenant: Callable[..., Tenant]
) -> None:
    """Killing app1 mid-load must not break availability or exceed quota."""
    quota = 50
    tenant = make_tenant(quota=quota, rate=1000, burst=1000)

    def _kill_app1() -> None:
        time.sleep(0.05)
        _compose("kill", "app1")

    killer = threading.Thread(target=_kill_app1, daemon=True)
    try:
        killer.start()
        counts = _fire_quotes(http, tenant.api_key, count=quota + 30, workers=12)
        killer.join(timeout=15)

        # Drain any remaining quota if an in-flight request hit app1 right as it died.
        remaining = _fire_quotes(http, tenant.api_key, count=20, workers=8)
        total_200 = counts[200] + remaining[200]
        total_429 = counts[429] + remaining[429]

        print(f"\n[kill app1] during={dict(counts)} after={dict(remaining)}")
        assert total_200 == quota, f"Expected exactly {quota} 200s, got {total_200}"
        assert total_429 >= 20
        assert counts[500] == 0 and remaining[500] == 0
    finally:
        _compose("start", "app1")
        _wait_ready(http)


def test_g3_redis_restart_under_load(
    http: httpx.Client, make_tenant: Callable[..., Tenant]
) -> None:
    """Restarting Redis (AOF appendfsync=always) fails closed during downtime
    and preserves quota counters on recovery."""
    quota = 40
    pre_used = 15
    tenant = make_tenant(quota=quota, rate=1000, burst=1000)

    before = _fire_quotes(http, tenant.api_key, count=pre_used, workers=5)
    assert before[200] == pre_used

    def _restart_redis() -> None:
        time.sleep(0.05)
        _compose("restart", "redis")

    restarter = threading.Thread(target=_restart_redis, daemon=True)
    restarter.start()
    during = _fire_quotes(http, tenant.api_key, count=30, workers=8)
    restarter.join(timeout=30)

    _wait_ready(http)

    after = _fire_quotes(http, tenant.api_key, count=quota, workers=8)
    total_200 = before[200] + during[200] + after[200]

    print(f"\n[redis restart] before={dict(before)} during={dict(during)} after={dict(after)}")
    assert total_200 == quota, f"Expected exactly {quota} 200s across restart, got {total_200}"
    assert during[500] == 0 and after[500] == 0
    # Any non-200/429 during restart must be fail-closed (503) or transport drop (0), never 500.
    unexpected = {k: v for k, v in during.items() if k not in (0, 200, 429, 503)}
    assert not unexpected, f"Unexpected status codes during Redis restart: {unexpected}"


def test_g3_redis_wipe_under_load(http: httpx.Client, make_tenant: Callable[..., Tenant]) -> None:
    """After FLUSHALL, the service fails closed (503) until the worker rebuilds
    auth state and counters from Postgres, without exceeding quota."""
    quota = 40
    pre_used = 15
    tenant = make_tenant(quota=quota, rate=1000, burst=1000)
    headers = {"Authorization": f"Bearer {tenant.api_key}"}

    before = _fire_quotes(http, tenant.api_key, count=pre_used, workers=5)
    assert before[200] == pre_used

    # Ensure Postgres has the 15 flushed events before wiping Redis.
    _wait_usage_flushed(http, headers, expected=pre_used)

    # Wipe Redis completely (simulating total Redis data loss).
    _compose("exec", "-T", "redis", "redis-cli", "FLUSHALL")

    # Immediately fire load while the worker detects the missing epoch and rebuilds.
    during = _fire_quotes(http, tenant.api_key, count=20, workers=6)

    _wait_ready(http, timeout_s=30.0)

    # Drain remaining quota after rebuild.
    after = _fire_quotes(http, tenant.api_key, count=quota, workers=8)
    total_200 = before[200] + during[200] + after[200]

    print(f"\n[redis wipe] before={dict(before)} during={dict(during)} after={dict(after)}")
    assert total_200 == quota, f"Expected exactly {quota} 200s across wipe, got {total_200}"
    assert during[500] == 0 and after[500] == 0
    unexpected = {k: v for k, v in during.items() if k not in (0, 200, 429, 503)}
    assert not unexpected, f"Unexpected status codes during Redis wipe: {unexpected}"
