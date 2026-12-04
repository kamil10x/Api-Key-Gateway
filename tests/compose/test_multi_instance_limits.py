# tests/compose/test_multi_instance_limits.py
"""G-1 through HTTP: 3 instances behind nginx must enforce limits exactly (NFR-02)."""

import math
import os
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import httpx
import pytest

from tests.compose.conftest import Tenant

pytestmark = pytest.mark.compose

ALLOWANCE = 20
ATTEMPTS = 10 * ALLOWANCE
WORKERS = 64
ROUNDS = 20
EXPECTED_INSTANCES = int(os.environ.get("EXPECTED_INSTANCES", "3"))

Result = tuple[int, str, str]  # status, error code ('' on 200), serving instance


def _hit(http: httpx.Client, api_key: str) -> Result:
    resp = http.get(
        "/v1/quote",
        headers={"Authorization": f"Bearer {api_key}", "X-Debug-Instance": "1"},
    )
    body: Any = {}
    if resp.headers.get("content-type", "").startswith("application/json"):
        body = resp.json()
    error = "" if resp.status_code == 200 else str(body.get("error", f"http_{resp.status_code}"))
    instance = resp.headers.get("x-upstream-addr", "").split(",")[-1].strip()
    return resp.status_code, error, instance


def _burst(http: httpx.Client, api_key: str, attempts: int) -> tuple[list[Result], float]:
    started = time.perf_counter()
    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        futures = [pool.submit(_hit, http, api_key) for _ in range(attempts)]
        results = [f.result() for f in futures]
    return results, time.perf_counter() - started


@pytest.mark.parametrize("round_no", range(ROUNDS))
def test_quota_is_exact_across_instances(
    http: httpx.Client, make_tenant: Any, round_no: int
) -> None:
    tenant: Tenant = make_tenant(quota=ALLOWANCE)
    results, _ = _burst(http, tenant.api_key, ATTEMPTS)

    codes = Counter(status for status, _, _ in results)
    errors = Counter(error for status, error, _ in results if status != 200)
    instances = {instance for _, _, instance in results if instance}
    print(
        f"round {round_no:2d}: 200={codes[200]} 429={codes[429]} "
        f"other={sum(codes.values()) - codes[200] - codes[429]} instances={len(instances)}"
    )

    assert codes[200] == ALLOWANCE
    assert codes[429] == ATTEMPTS - ALLOWANCE
    assert errors == Counter({"quota_exceeded": ATTEMPTS - ALLOWANCE})  # no 5xx, no rate_limited
    assert len(instances) == EXPECTED_INSTANCES  # every replica really took part

    usage = http.get("/usage", headers={"Authorization": f"Bearer {tenant.api_key}"}).json()
    assert usage["used"] == ALLOWANCE  # the shared counter did not overshoot either


def test_rate_limit_is_exact_across_instances(http: httpx.Client, make_tenant: Any) -> None:
    burst, rate = 30, 1
    tenant: Tenant = make_tenant(quota=100_000, rate=rate, burst=burst)
    results, elapsed = _burst(http, tenant.api_key, ATTEMPTS)

    admitted = sum(1 for status, _, _ in results if status == 200)
    ceiling = burst + math.floor(rate * elapsed) + 1  # the bucket refills while the burst runs
    print(f"rate test: admitted={admitted} burst={burst} elapsed={elapsed:.2f}s ceiling={ceiling}")

    assert burst <= admitted <= ceiling
    rejected = Counter(error for status, error, _ in results if status != 200)
    assert rejected == Counter({"rate_limited": ATTEMPTS - admitted})
