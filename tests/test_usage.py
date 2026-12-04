# tests/test_usage.py
import uuid
from datetime import UTC, datetime
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker

from app.api.usage import get_now
from app.core.admission import get_limiter
from app.models.usage import UsageHourly
from app.services import usage_service
from tests.conftest import UNKNOWN_ID, make_org, make_plan
from tests.fakes import FakeUsageCounter

NOW = datetime(2026, 12, 4, 9, 41, 7, tzinfo=UTC)
SEED = {
    datetime(2026, 12, 3, 22, tzinfo=UTC): 3,
    datetime(2026, 12, 4, 8, tzinfo=UTC): 5,
    datetime(2026, 12, 4, 9, tzinfo=UTC): 7,
}


@pytest.fixture(autouse=True)
def _fixed_clock(app: FastAPI) -> None:
    app.dependency_overrides[get_now] = lambda: NOW


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _seed(sf: sessionmaker[Session], org_id: str, rows: dict[datetime, int]) -> None:
    with sf() as session:
        for hour, count in rows.items():
            session.add(UsageHourly(org_id=uuid.UUID(org_id), hour=hour, count=count))
        session.commit()


def _org_with_key(
    client: TestClient, auth: dict[str, str], name: str = "acme", **plan: Any
) -> tuple[dict[str, Any], str]:
    created = make_plan(client, auth, name=f"plan-{name}", **plan)
    org = make_org(client, auth, created["id"], name=name)
    key = client.post(f"/admin/orgs/{org['id']}/keys", headers=auth).json()["api_key"]
    return org, str(key)


def test_customer_sees_live_quota_and_period(
    client: TestClient, auth: dict[str, str], usage_counter: FakeUsageCounter
) -> None:
    org, key = _org_with_key(client, auth)
    usage_counter.used[uuid.UUID(org["id"])] = 412
    resp = client.get("/usage", headers=_bearer(key))
    assert resp.status_code == 200
    assert resp.headers["cache-control"] == "no-store"
    body = resp.json()
    assert body["org_id"] == org["id"]
    assert body["plan"] == "plan-acme"
    assert (body["quota"], body["used"], body["remaining"]) == (100_000, 412, 99_588)
    assert body["period"] == {"start": "2026-12-01T00:00:00Z", "end": "2027-01-01T00:00:00Z"}
    assert body["granularity"] == "hour"
    assert body["as_of"] == "2026-12-04T09:41:07Z"


def test_hourly_series_is_zero_filled_and_ordered(
    client: TestClient, auth: dict[str, str], session_factory: sessionmaker[Session]
) -> None:
    org, key = _org_with_key(client, auth)
    _seed(session_factory, org["id"], SEED)
    series = client.get("/usage", headers=_bearer(key)).json()["series"]
    assert len(series) == 3 * 24 + 10  # Dec 1 00:00 up to and including the 09:00 bucket
    assert series[0] == {"start": "2026-12-01T00:00:00Z", "count": 0}
    assert series[-1] == {"start": "2026-12-04T09:00:00Z", "count": 7}
    assert sum(p["count"] for p in series) == 15
    assert [p["start"] for p in series] == sorted(p["start"] for p in series)


def test_daily_series_sums_hours_in_utc(
    client: TestClient, auth: dict[str, str], session_factory: sessionmaker[Session]
) -> None:
    org, key = _org_with_key(client, auth)
    _seed(session_factory, org["id"], SEED)
    body = client.get("/usage", headers=_bearer(key), params={"granularity": "day"}).json()
    assert body["series"] == [
        {"start": "2026-12-01T00:00:00Z", "count": 0},
        {"start": "2026-12-02T00:00:00Z", "count": 0},
        {"start": "2026-12-03T00:00:00Z", "count": 3},
        {"start": "2026-12-04T00:00:00Z", "count": 12},
    ]


def test_explicit_window(
    client: TestClient, auth: dict[str, str], session_factory: sessionmaker[Session]
) -> None:
    org, key = _org_with_key(client, auth)
    _seed(session_factory, org["id"], SEED)
    params = {"from": "2026-12-04T08:00:00Z", "to": "2026-12-04T10:00:00Z"}
    series = client.get("/usage", headers=_bearer(key), params=params).json()["series"]
    assert [p["count"] for p in series] == [5, 7]


def test_long_daily_range_is_allowed(client: TestClient, auth: dict[str, str]) -> None:
    _, key = _org_with_key(client, auth)
    params = {"granularity": "day", "from": "2026-10-01T00:00:00Z", "to": "2026-12-01T00:00:00Z"}
    resp = client.get("/usage", headers=_bearer(key), params=params)
    assert resp.status_code == 200
    assert len(resp.json()["series"]) == 61


@pytest.mark.parametrize(
    "params",
    [
        {"from": "2026-12-04T10:00:00Z", "to": "2026-12-04T09:00:00Z"},
        {"from": "2026-10-01T00:00:00Z", "to": "2026-12-01T00:00:00Z"},  # 61 days of hours
        {"granularity": "minute"},
        {"from": "not-a-date"},
    ],
)
def test_invalid_window_is_rejected(
    client: TestClient, auth: dict[str, str], params: dict[str, str]
) -> None:
    _, key = _org_with_key(client, auth)
    resp = client.get("/usage", headers=_bearer(key), params=params)
    assert resp.status_code == 422
    assert resp.json()["error"] == "validation_error"


def test_customers_only_see_their_own_org(
    client: TestClient,
    auth: dict[str, str],
    session_factory: sessionmaker[Session],
    usage_counter: FakeUsageCounter,
) -> None:
    org_a, _ = _org_with_key(client, auth, name="alpha")
    org_b, key_b = _org_with_key(client, auth, name="beta")
    _seed(session_factory, org_a["id"], SEED)
    usage_counter.used[uuid.UUID(org_a["id"])] = 99

    body = client.get("/usage", headers=_bearer(key_b)).json()
    assert body["org_id"] == org_b["id"]
    assert body["used"] == 0
    assert sum(p["count"] for p in body["series"]) == 0

    resp = client.get("/usage", headers=_bearer(key_b), params={"org_id": org_a["id"]})
    assert resp.status_code == 403
    assert resp.json()["error"] == "forbidden"


def test_operator_reads_any_org_with_org_id(
    client: TestClient,
    auth: dict[str, str],
    session_factory: sessionmaker[Session],
    usage_counter: FakeUsageCounter,
) -> None:
    org, _ = _org_with_key(client, auth)
    _seed(session_factory, org["id"], SEED)
    usage_counter.used[uuid.UUID(org["id"])] = 15
    resp = client.get("/usage", headers=auth, params={"org_id": org["id"]})
    assert resp.status_code == 200
    body = resp.json()
    assert (body["org_id"], body["used"], body["quota"]) == (org["id"], 15, 100_000)
    assert sum(p["count"] for p in body["series"]) == 15


def test_operator_needs_org_id_and_a_real_org(client: TestClient, auth: dict[str, str]) -> None:
    missing = client.get("/usage", headers=auth)
    assert missing.status_code == 422
    assert missing.json()["error"] == "validation_error"
    unknown = client.get("/usage", headers=auth, params={"org_id": UNKNOWN_ID})
    assert unknown.status_code == 404
    assert unknown.json()["error"] == "org_not_found"


@pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer nope"}, _bearer("qk_abc_def")])
def test_bad_credentials_get_the_uniform_401(client: TestClient, headers: dict[str, str]) -> None:
    resp = client.get("/usage", headers=headers)
    assert resp.status_code == 401
    assert resp.json()["error"] == "invalid_api_key"


def test_downgrade_below_usage_reports_zero_remaining(
    client: TestClient, auth: dict[str, str], usage_counter: FakeUsageCounter
) -> None:
    org, key = _org_with_key(client, auth, monthly_quota=100)
    usage_counter.used[uuid.UUID(org["id"])] = 412
    body = client.get("/usage", headers=_bearer(key)).json()
    assert (body["quota"], body["used"], body["remaining"]) == (100, 412, 0)


def test_counters_unavailable_is_503(
    client: TestClient, auth: dict[str, str], usage_counter: FakeUsageCounter
) -> None:
    _, key = _org_with_key(client, auth)
    usage_counter.unavailable = True
    resp = client.get("/usage", headers=_bearer(key))
    assert resp.status_code == 503
    assert resp.headers["retry-after"] == "1"
    assert resp.json()["error"] == "service_unavailable"


def test_postgres_outage_keeps_live_quota(
    client: TestClient,
    auth: dict[str, str],
    usage_counter: FakeUsageCounter,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    org, key = _org_with_key(client, auth)
    usage_counter.used[uuid.UUID(org["id"])] = 7

    def down(*_: Any, **__: Any) -> Any:
        raise OperationalError("SELECT 1", {}, Exception("postgres down"))

    monkeypatch.setattr(usage_service, "usage_series", down)
    resp = client.get("/usage", headers=_bearer(key))
    assert resp.status_code == 200
    body = resp.json()
    assert body["series"] is None
    assert (body["used"], body["remaining"]) == (7, 99_993)


class _ExplodingLimiter:
    def admit(self, **_: Any) -> Any:
        raise AssertionError("GET /usage must not be admitted")

    def void(self, *_: Any, **__: Any) -> Any:
        raise AssertionError("GET /usage must not be admitted")


def test_usage_is_never_metered(app: FastAPI, client: TestClient, auth: dict[str, str]) -> None:
    app.dependency_overrides[get_limiter] = lambda: _ExplodingLimiter()
    _, key = _org_with_key(client, auth)
    for _ in range(3):
        assert client.get("/usage", headers=_bearer(key)).status_code == 200
