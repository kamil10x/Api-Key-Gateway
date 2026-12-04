"""Fixtures for tests that run against the real Compose stack through nginx."""

import os
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass

import httpx
import pytest

BASE_URL = os.environ.get("BASE_URL", "http://localhost:8080")
ADMIN_TOKEN = os.environ.get("ADMIN_TOKEN", "")


@dataclass(frozen=True)
class Tenant:
    org_id: str
    api_key: str


@pytest.fixture(scope="session")
def http() -> Iterator[httpx.Client]:
    if not ADMIN_TOKEN:
        pytest.skip("set ADMIN_TOKEN to the value the stack runs with")
    client = httpx.Client(base_url=BASE_URL, timeout=10, limits=httpx.Limits(max_connections=128))
    try:
        client.get("/healthz").raise_for_status()
    except httpx.HTTPError:
        client.close()
        pytest.skip(f"Compose stack not reachable at {BASE_URL} (docker compose up -d)")
    yield client
    client.close()


@pytest.fixture
def make_tenant(http: httpx.Client) -> Callable[..., Tenant]:
    """A fresh plan, org and key per call, so no test sees another test's counters."""
    admin = {"Authorization": f"Bearer {ADMIN_TOKEN}"}

    def _make(*, quota: int, rate: int = 1000, burst: int = 1000) -> Tenant:
        suffix = uuid.uuid4().hex[:10]
        plan = http.post(
            "/admin/plans",
            headers=admin,
            json={
                "name": f"g1-{suffix}",
                "rate_limit_per_second": rate,
                "burst": burst,
                "monthly_quota": quota,
            },
        )
        plan.raise_for_status()
        org = http.post(
            "/admin/orgs",
            headers=admin,
            json={"name": f"g1-{suffix}", "plan_id": plan.json()["id"]},
        )
        org.raise_for_status()
        key = http.post(f"/admin/orgs/{org.json()['id']}/keys", headers=admin, json={})
        key.raise_for_status()
        return Tenant(org_id=str(org.json()["id"]), api_key=str(key.json()["api_key"]))

    return _make
