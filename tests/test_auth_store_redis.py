"""Real-Redis tests: the auth store, immediate revocation, rebuild after a wipe, and repair sync."""

import uuid
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from httpx import Response  # add to imports at top
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.core.auth_store import (
    KeyEntry,
    RedisAuthStore,
    get_auth_store,
    key_name,
    org_name,
)
from app.core.limiter import EPOCH_KEY
from app.data.redis_client import RedisClient
from app.models import ApiKey
from app.worker.reconcile import Reconciler
from tests.conftest import make_org, make_plan

pytestmark = pytest.mark.integration


@pytest.fixture
def store(app: FastAPI, redis_client: RedisClient) -> RedisAuthStore:
    real = RedisAuthStore(redis_client)
    app.dependency_overrides[get_auth_store] = lambda: real
    return real


def issue(client: TestClient, auth: dict[str, str], org_id: str) -> dict[str, Any]:
    resp = client.post(f"/admin/orgs/{org_id}/keys", headers=auth)
    assert resp.status_code == 201, resp.text
    body: dict[str, Any] = resp.json()
    return body


def quote(client: TestClient, api_key: str) -> int:
    resp: Response = client.get("/v1/quote", headers={"Authorization": f"Bearer {api_key}"})
    return resp.status_code


def test_entries_round_trip_and_replacement_drops_stale_fields(
    redis_client: RedisClient,
) -> None:
    real = RedisAuthStore(redis_client)
    entry = KeyEntry("abc123", uuid.uuid4(), uuid.uuid4(), "h" * 64, expires_at=1_900_000_000.5)
    real.put_keys([entry])
    got = real.lookup_key("abc123")
    assert got.ready and got.entry == entry
    real.put_keys([replace(entry, expires_at=None)])
    after = real.lookup_key("abc123").entry
    assert after is not None and after.expires_at is None  # no stale expires_at left behind
    real.delete_key("abc123")
    assert real.lookup_key("abc123").entry is None


def test_lookup_is_not_ready_without_the_epoch(redis_client: RedisClient) -> None:
    real = RedisAuthStore(redis_client)
    assert real.lookup_key("nope").ready is True
    redis_client.delete(EPOCH_KEY)
    assert real.lookup_key("nope").ready is False


def test_revocation_is_immediate_with_real_redis(
    client: TestClient,
    auth: dict[str, str],
    store: RedisAuthStore,
    redis_client: RedisClient,
) -> None:
    org = make_org(client, auth, make_plan(client, auth)["id"])
    key = issue(client, auth, org["id"])
    assert quote(client, key["api_key"]) == 200
    assert client.post(f"/admin/keys/{key['key_id']}/revoke", headers=auth).status_code == 200
    assert not redis_client.exists(key_name(key["prefix"]))
    assert quote(client, key["api_key"]) == 401


def test_rebuild_after_a_wipe_restores_keys_and_orgs(
    client: TestClient,
    auth: dict[str, str],
    store: RedisAuthStore,
    redis_client: RedisClient,
    session_factory: sessionmaker[Session],
) -> None:
    plan = make_plan(client, auth)
    org = make_org(client, auth, plan["id"])
    active = issue(client, auth, org["id"])
    revoked = issue(client, auth, org["id"])
    client.post(f"/admin/keys/{revoked['key_id']}/revoke", headers=auth)
    rotating = issue(client, auth, org["id"])
    replacement = client.post(
        f"/admin/keys/{rotating['key_id']}/rotate", headers=auth, json={"grace_seconds": 300}
    ).json()

    redis_client.flushdb()  # the wipe
    assert store.lookup_key(active["prefix"]).ready is False
    assert quote(client, active["api_key"]) == 503  # fail closed until rebuilt

    assert Reconciler(redis_client, session_factory).ensure_epoch() is not None

    assert store.lookup_key(active["prefix"]).entry is not None
    assert store.lookup_key(revoked["prefix"]).entry is None  # revoked keys never come back
    old_entry = store.lookup_key(rotating["prefix"]).entry
    assert old_entry is not None and old_entry.expires_at is not None  # grace deadline survives
    assert store.lookup_key(replacement["prefix"]).entry is not None
    org_entry = store.get_org(uuid.UUID(org["id"]))
    assert org_entry is not None and org_entry.limits.burst == plan["burst"]
    assert quote(client, active["api_key"]) == 200
    assert quote(client, revoked["api_key"]) == 401


def _setup(client: TestClient, auth: dict[str, str]) -> tuple[dict[str, Any], dict[str, Any]]:
    org = make_org(client, auth, make_plan(client, auth)["id"])
    return org, issue(client, auth, org["id"])


def test_sync_repairs_a_missing_entry(
    client: TestClient,
    auth: dict[str, str],
    store: RedisAuthStore,
    redis_client: RedisClient,
    session_factory: sessionmaker[Session],
) -> None:
    _, key = _setup(client, auth)
    redis_client.delete(key_name(key["prefix"]))
    assert quote(client, key["api_key"]) == 401
    result = Reconciler(redis_client, session_factory).sync_auth_state()
    assert (result.keys, result.orgs) == (1, 0)
    assert quote(client, key["api_key"]) == 200


def test_sync_removes_an_entry_for_a_revoked_key(
    client: TestClient,
    auth: dict[str, str],
    store: RedisAuthStore,
    redis_client: RedisClient,
    session_factory: sessionmaker[Session],
) -> None:
    _, key = _setup(client, auth)
    with session_factory() as session, session.begin():  # a revoke whose Redis delete failed
        session.scalars(select(ApiKey)).one().revoked_at = datetime.now(UTC)
    assert quote(client, key["api_key"]) == 200  # the window the sync closes
    assert Reconciler(redis_client, session_factory).sync_auth_state().keys == 1
    assert quote(client, key["api_key"]) == 401


def test_sync_removes_an_orphan_entry(
    redis_client: RedisClient, session_factory: sessionmaker[Session]
) -> None:
    real = RedisAuthStore(redis_client)
    real.put_keys([KeyEntry("orphan1", uuid.uuid4(), uuid.uuid4(), "h" * 64)])
    assert Reconciler(redis_client, session_factory).sync_auth_state().keys == 1
    assert real.lookup_key("orphan1").entry is None


def test_sync_repairs_a_tampered_org_entry(
    client: TestClient,
    auth: dict[str, str],
    store: RedisAuthStore,
    redis_client: RedisClient,
    session_factory: sessionmaker[Session],
) -> None:
    org, key = _setup(client, auth)
    redis_client.hset(org_name(uuid.UUID(org["id"])), "active", "0")
    assert quote(client, key["api_key"]) == 403
    result = Reconciler(redis_client, session_factory).sync_auth_state()
    assert (result.keys, result.orgs) == (0, 1)
    assert quote(client, key["api_key"]) == 200


def test_sync_is_a_no_op_when_everything_matches(
    client: TestClient,
    auth: dict[str, str],
    store: RedisAuthStore,
    redis_client: RedisClient,
    session_factory: sessionmaker[Session],
) -> None:
    _setup(client, auth)
    result = Reconciler(redis_client, session_factory).sync_auth_state()
    assert (result.keys, result.orgs) == (0, 0)
