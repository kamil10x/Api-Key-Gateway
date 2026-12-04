import uuid
from typing import Any

import pytest
import redis as redis_lib  # noqa: F401  (kept for the Redis fixture type)
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import Session, sessionmaker

from app.core.auth_store import (
    AuthStoreUnavailableError,
    OrgEntry,
    RedisAuthStore,
    entry_for_org,
)
from app.core.limiter import Admission, Limiter
from app.data.redis_client import RedisClient
from app.models import Org, Plan
from app.services import org_service
from tests.conftest import UNKNOWN_ID, make_org, make_plan
from tests.fakes import FakeAuthStore, FakeUsageCounter


def _put(client: TestClient, auth: dict[str, str], org_id: str, plan_id: str) -> Any:
    return client.put(f"/admin/orgs/{org_id}/plan", headers=auth, json={"plan_id": plan_id})


def _audit_rows(sf: sessionmaker[Session]) -> int:
    with sf() as session:
        return int(session.execute(text("SELECT count(*) FROM audit_log")).scalar_one())


def test_change_plan_updates_postgres_and_redis_entry(
    client: TestClient, auth: dict[str, str], auth_store: FakeAuthStore
) -> None:
    free = make_plan(
        client, auth, name="free", rate_limit_per_second=2, burst=5, monthly_quota=1000
    )
    pro = make_plan(client, auth, name="pro")
    org = make_org(client, auth, free["id"])

    resp = _put(client, auth, org["id"], pro["id"])
    assert resp.status_code == 200
    assert resp.json()["plan_id"] == pro["id"]

    entry = auth_store.get_org(uuid.UUID(org["id"]))
    assert entry is not None
    assert entry.plan_id == uuid.UUID(pro["id"])
    assert (entry.limits.burst, entry.limits.monthly_quota) == (40, 100_000)
    assert client.get("/admin/orgs", headers=auth).json()[0]["plan_id"] == pro["id"]


def test_change_is_audited_and_same_plan_is_a_noop(
    client: TestClient, auth: dict[str, str], session_factory: sessionmaker[Session]
) -> None:
    free = make_plan(client, auth, name="free")
    pro = make_plan(client, auth, name="pro")
    org = make_org(client, auth, free["id"])
    before = _audit_rows(session_factory)

    assert _put(client, auth, org["id"], pro["id"]).status_code == 200
    assert _audit_rows(session_factory) == before + 1
    assert _put(client, auth, org["id"], pro["id"]).status_code == 200  # same plan again
    assert _audit_rows(session_factory) == before + 1


def test_used_quota_carries_over_and_limits_change_at_once(
    client: TestClient, auth: dict[str, str], usage_counter: FakeUsageCounter
) -> None:
    small = make_plan(client, auth, name="small", monthly_quota=50)
    large = make_plan(client, auth, name="large", monthly_quota=200)
    tiny = make_plan(client, auth, name="tiny", monthly_quota=20)
    org = make_org(client, auth, small["id"])
    key = client.post(f"/admin/orgs/{org['id']}/keys", headers=auth).json()["api_key"]
    headers = {"Authorization": f"Bearer {key}"}
    usage_counter.used[uuid.UUID(org["id"])] = 40

    assert _put(client, auth, org["id"], large["id"]).status_code == 200
    body = client.get("/usage", headers=headers).json()
    assert (body["quota"], body["used"], body["remaining"]) == (200, 40, 160)

    assert _put(client, auth, org["id"], tiny["id"]).status_code == 200
    body = client.get("/usage", headers=headers).json()
    assert (body["quota"], body["used"], body["remaining"]) == (20, 40, 0)


def test_unknown_org_or_plan_is_404(client: TestClient, auth: dict[str, str]) -> None:
    plan = make_plan(client, auth)
    org = make_org(client, auth, plan["id"])
    no_org = _put(client, auth, UNKNOWN_ID, plan["id"])
    assert (no_org.status_code, no_org.json()["error"]) == (404, "org_not_found")
    no_plan = _put(client, auth, org["id"], UNKNOWN_ID)
    assert (no_plan.status_code, no_plan.json()["error"]) == (404, "plan_not_found")


@pytest.mark.parametrize("body", [{}, {"plan_id": "nope"}, {"plan_id": UNKNOWN_ID, "x": 1}])
def test_invalid_body_is_422(
    client: TestClient, auth: dict[str, str], body: dict[str, Any]
) -> None:
    org = make_org(client, auth, make_plan(client, auth)["id"])
    resp = client.put(f"/admin/orgs/{org['id']}/plan", headers=auth, json=body)
    assert resp.status_code == 422


def test_redis_down_changes_nothing(
    client: TestClient,
    auth: dict[str, str],
    auth_store: FakeAuthStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    free = make_plan(client, auth, name="free")
    pro = make_plan(client, auth, name="pro")
    org = make_org(client, auth, free["id"])

    def down(entry: OrgEntry) -> None:
        raise AuthStoreUnavailableError

    monkeypatch.setattr(auth_store, "put_org", down)
    resp = _put(client, auth, org["id"], pro["id"])
    assert resp.status_code == 503
    assert resp.headers["retry-after"] == "1"
    assert client.get("/admin/orgs", headers=auth).json()[0]["plan_id"] == free["id"]


# --- real Redis: the counter survives the plan change (G-3, D-13) -------------------


def _setup(
    sf: sessionmaker[Session], rc: RedisClient, quota_a: int, quota_b: int
) -> tuple[RedisAuthStore, Limiter, uuid.UUID, uuid.UUID]:
    with sf() as session:
        a = Plan(name="a", rate_limit_per_second=100, burst=100, monthly_quota=quota_a)
        b = Plan(name="b", rate_limit_per_second=100, burst=100, monthly_quota=quota_b)
        session.add_all([a, b])
        session.flush()
        org = Org(name="acme", plan_id=a.id, is_active=True)
        session.add(org)
        session.commit()
        store = RedisAuthStore(rc)
        store.put_org(entry_for_org(org, a))
        return store, Limiter(rc), org.id, b.id


def _admit(
    store: RedisAuthStore,
    limiter: Limiter,
    org_id: uuid.UUID,
    request_id: str | None = None,
    idem: bool = False,
) -> Admission:
    entry = store.get_org(org_id)  # limits come from the auth entry, as on the request path
    assert entry is not None
    return limiter.admit(
        org_id=org_id,
        key_id=uuid.uuid4(),
        limits=entry.limits,
        request_id=request_id or uuid.uuid4().hex,
        use_idem=idem,
    )


@pytest.mark.integration
def test_upgrade_keeps_usage_and_applies_at_once(
    session_factory: sessionmaker[Session], redis_client: RedisClient
) -> None:
    store, limiter, org_id, plan_b = _setup(session_factory, redis_client, 5, 100)
    for _ in range(3):
        last = _admit(store, limiter, org_id)
        assert last.allowed
    assert last.remaining == 2

    with session_factory() as db:
        org_service.change_plan(db, store, org_id, plan_b)

    after = _admit(store, limiter, org_id)
    assert after.allowed
    assert after.remaining == 100 - 4  # the three earlier admits still count


@pytest.mark.integration
def test_downgrade_below_usage_blocks_until_next_month(
    session_factory: sessionmaker[Session], redis_client: RedisClient
) -> None:
    store, limiter, org_id, plan_b = _setup(session_factory, redis_client, 100, 2)
    for _ in range(4):
        assert _admit(store, limiter, org_id).allowed

    with session_factory() as db:
        org_service.change_plan(db, store, org_id, plan_b)

    blocked = _admit(store, limiter, org_id)
    assert not blocked.allowed
    assert blocked.reason == "quota_exceeded"


@pytest.mark.integration
def test_replay_after_downgrade_never_reports_negative_remaining(
    session_factory: sessionmaker[Session], redis_client: RedisClient
) -> None:
    store, limiter, org_id, plan_b = _setup(session_factory, redis_client, 10, 2)
    assert _admit(store, limiter, org_id, request_id="r-1", idem=True).allowed
    for _ in range(3):
        assert _admit(store, limiter, org_id).allowed

    with session_factory() as db:
        org_service.change_plan(db, store, org_id, plan_b)

    replay = _admit(store, limiter, org_id, request_id="r-1", idem=True)
    assert replay.allowed
    assert replay.reason == "replay"
    assert replay.remaining == 0
