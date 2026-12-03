"""Key rotation, revocation and the Redis-only request path (D-08, D-09, T-02, T-08, T-13)."""

import time
import uuid
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from httpx import Response
from sqlalchemy import event, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import settings
from app.core.keys import parse_key
from app.data.db import get_db
from app.models import ApiKey, AuditLog
from tests.conftest import make_org, make_plan
from tests.fakes import FakeAuthStore


@pytest.fixture
def org_id(client: TestClient, auth: dict[str, str]) -> str:
    return str(make_org(client, auth, make_plan(client, auth)["id"])["id"])


def create_key(client: TestClient, auth: dict[str, str], org: str) -> dict[str, Any]:
    resp = client.post(f"/admin/orgs/{org}/keys", headers=auth, json={"label": "ci"})
    assert resp.status_code == 201, resp.text
    body: dict[str, Any] = resp.json()
    return body


def rotate(client: TestClient, auth: dict[str, str], key_id: str, **body: Any) -> Response:
    resp: Response = client.post(f"/admin/keys/{key_id}/rotate", headers=auth, json=body or None)
    return resp


def revoke(client: TestClient, auth: dict[str, str], key_id: str) -> Response:
    resp: Response = client.post(f"/admin/keys/{key_id}/revoke", headers=auth)
    return resp


def quote(client: TestClient, api_key: str) -> int:
    resp: Response = client.get("/v1/quote", headers={"Authorization": f"Bearer {api_key}"})
    return resp.status_code


# ---- rotation (D-08) -----------------------------------------------------------------


def test_rotation_keeps_both_keys_working(
    client: TestClient, auth: dict[str, str], org_id: str
) -> None:
    old = create_key(client, auth, org_id)
    resp = rotate(client, auth, old["key_id"])
    assert resp.status_code == 201
    assert resp.headers["cache-control"] == "no-store"
    new = resp.json()
    assert new["rotated_from_id"] == old["key_id"]
    assert new["api_key"] != old["api_key"]
    assert new["label"] == "ci"
    assert quote(client, old["api_key"]) == 200
    assert quote(client, new["api_key"]) == 200


def test_default_grace_comes_from_settings(
    client: TestClient, auth: dict[str, str], org_id: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "rotation_grace_seconds", 120)
    body = rotate(client, auth, create_key(client, auth, org_id)["key_id"]).json()
    assert body["grace_seconds"] == 120
    expires = datetime.fromisoformat(body["old_key_expires_at"])
    assert 115 < (expires - datetime.now(UTC)).total_seconds() <= 121


def test_grace_can_be_set_per_rotation_and_is_capped(
    client: TestClient, auth: dict[str, str], org_id: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = rotate(client, auth, create_key(client, auth, org_id)["key_id"], grace_seconds=60)
    assert first.json()["grace_seconds"] == 60

    too_long = rotate(
        client, auth, create_key(client, auth, org_id)["key_id"], grace_seconds=7 * 86400 + 1
    )
    assert too_long.status_code == 422

    monkeypatch.setattr(settings, "rotation_grace_seconds", 10**9)  # misconfigured: capped
    capped = rotate(client, auth, create_key(client, auth, org_id)["key_id"])
    assert capped.json()["grace_seconds"] == 7 * 86400


def test_old_key_stops_after_the_grace_window(
    client: TestClient, auth: dict[str, str], org_id: str, auth_store: FakeAuthStore
) -> None:
    old = create_key(client, auth, org_id)
    new = rotate(client, auth, old["key_id"], grace_seconds=60).json()
    entry = auth_store.keys[old["prefix"]]
    assert entry.expires_at is not None  # the old entry carries the deadline
    auth_store.keys[old["prefix"]] = replace(entry, expires_at=time.time() - 1)  # grace over
    assert quote(client, old["api_key"]) == 401
    assert quote(client, new["api_key"]) == 200


def test_only_active_keys_rotate(client: TestClient, auth: dict[str, str], org_id: str) -> None:
    key = create_key(client, auth, org_id)
    assert rotate(client, auth, key["key_id"]).status_code == 201
    again = rotate(client, auth, key["key_id"])  # now rotating_out
    assert again.status_code == 409
    assert again.json()["error"] == "key_not_active"

    other = create_key(client, auth, org_id)
    revoke(client, auth, other["key_id"])
    assert rotate(client, auth, other["key_id"]).status_code == 409

    missing = rotate(client, auth, str(uuid.uuid4()))
    assert missing.status_code == 404
    assert missing.json()["error"] == "key_not_found"


def test_a_replacement_can_be_rotated_again(
    client: TestClient, auth: dict[str, str], org_id: str
) -> None:
    first = rotate(client, auth, create_key(client, auth, org_id)["key_id"]).json()
    second = rotate(client, auth, first["key_id"])
    assert second.status_code == 201
    assert second.json()["rotated_from_id"] == first["key_id"]


def test_database_rejects_a_second_replacement(session_factory: sessionmaker[Session]) -> None:
    with session_factory() as session:
        old = ApiKey(org_id=uuid.uuid4(), prefix="p-old", key_hash="h-old")
        session.add(old)
        session.flush()
        session.add(
            ApiKey(org_id=old.org_id, prefix="p-r1", key_hash="h-r1", rotated_from_id=old.id)
        )
        session.flush()
        session.add(
            ApiKey(org_id=old.org_id, prefix="p-r2", key_hash="h-r2", rotated_from_id=old.id)
        )
        with pytest.raises(IntegrityError):
            session.flush()
        session.rollback()


# ---- revocation (D-09, T-02) ---------------------------------------------------------


def test_revoke_is_immediate_and_idempotent(
    client: TestClient, auth: dict[str, str], org_id: str, auth_store: FakeAuthStore
) -> None:
    key = create_key(client, auth, org_id)
    assert quote(client, key["api_key"]) == 200
    resp = revoke(client, auth, key["key_id"])
    assert resp.status_code == 200
    assert resp.json()["state"] == "revoked"
    assert key["prefix"] not in auth_store.keys
    assert quote(client, key["api_key"]) == 401  # the very next request
    assert revoke(client, auth, key["key_id"]).status_code == 200  # safe to repeat
    assert revoke(client, auth, str(uuid.uuid4())).status_code == 404


def test_a_rotating_out_key_can_be_revoked(
    client: TestClient, auth: dict[str, str], org_id: str
) -> None:
    old = create_key(client, auth, org_id)
    new = rotate(client, auth, old["key_id"]).json()
    assert revoke(client, auth, old["key_id"]).status_code == 200
    assert quote(client, old["api_key"]) == 401
    assert quote(client, new["api_key"]) == 200


def test_revoke_can_be_retried_after_a_redis_failure(
    client: TestClient,
    auth: dict[str, str],
    org_id: str,
    auth_store: FakeAuthStore,
    session_factory: sessionmaker[Session],
) -> None:
    key = create_key(client, auth, org_id)
    auth_store.down = True
    failed = revoke(client, auth, key["key_id"])
    assert failed.status_code == 500
    assert failed.json()["error"] == "redis_update_failed"
    with session_factory() as session:  # Postgres already says revoked
        assert session.scalars(select(ApiKey)).one().revoked_at is not None

    auth_store.down = False
    assert key["prefix"] in auth_store.keys  # the documented window: stale entry still there
    assert quote(client, key["api_key"]) == 200
    assert revoke(client, auth, key["key_id"]).status_code == 200  # the retry closes it
    assert quote(client, key["api_key"]) == 401


def test_create_with_redis_down_changes_nothing(
    client: TestClient,
    auth: dict[str, str],
    org_id: str,
    auth_store: FakeAuthStore,
    session_factory: sessionmaker[Session],
) -> None:
    auth_store.down = True
    resp = client.post(f"/admin/orgs/{org_id}/keys", headers=auth)
    assert resp.status_code == 503
    assert resp.json()["error"] == "service_unavailable"
    auth_store.down = False
    with session_factory() as session:
        assert list(session.scalars(select(ApiKey))) == []


def test_rotate_with_redis_down_changes_nothing(
    client: TestClient,
    auth: dict[str, str],
    org_id: str,
    auth_store: FakeAuthStore,
    session_factory: sessionmaker[Session],
) -> None:
    key = create_key(client, auth, org_id)
    auth_store.down = True
    assert rotate(client, auth, key["key_id"]).status_code == 503
    auth_store.down = False
    with session_factory() as session:
        row = session.scalars(select(ApiKey)).one()  # no replacement row
        assert row.expires_at is None  # and the old key is still active
    assert rotate(client, auth, key["key_id"]).status_code == 201  # a retry just works


# ---- audit (FR-13, T-14) -------------------------------------------------------------


def test_admin_actions_are_audited_without_secrets(
    client: TestClient,
    auth: dict[str, str],
    org_id: str,
    session_factory: sessionmaker[Session],
) -> None:
    old = create_key(client, auth, org_id)
    new = rotate(client, auth, old["key_id"]).json()
    revoke(client, auth, old["key_id"])
    with session_factory() as session:
        rows = list(session.scalars(select(AuditLog).order_by(AuditLog.id)))
    assert [r.action for r in rows] == [
        "plan.create",
        "org.create",
        "key.create",
        "key.rotate",
        "key.revoke",
    ]
    dump = " ".join(f"{r.actor} {r.action} {r.org_id} {r.target_id} {r.payload}" for r in rows)
    for issued in (old, new):
        parsed = parse_key(issued["api_key"])
        assert parsed is not None
        assert issued["api_key"] not in dump
        assert parsed[1] not in dump


# ---- the request path never needs Postgres (T-08, T-13) ------------------------------


def test_quote_path_makes_no_sql_queries(
    client: TestClient,
    auth: dict[str, str],
    org_id: str,
    session_factory: sessionmaker[Session],
) -> None:
    key = create_key(client, auth, org_id)
    engine = session_factory.kw["bind"]
    statements: list[str] = []

    def count(_conn: Any, _cursor: Any, statement: str, *_args: Any) -> None:
        statements.append(statement)

    event.listen(engine, "before_cursor_execute", count)
    try:
        for _ in range(5):
            assert quote(client, key["api_key"]) == 200
        for bad in ("garbage", "qk_ffffffffffff_nope", f"qk_{key['prefix']}_wrongsecret"):
            assert quote(client, bad) == 401
    finally:
        event.remove(engine, "before_cursor_execute", count)
    assert statements == []  # valid, unknown, malformed and wrong keys: zero queries


def test_quote_path_survives_a_database_outage(
    client: TestClient, auth: dict[str, str], org_id: str, app: FastAPI
) -> None:
    key = create_key(client, auth, org_id)

    def broken_db() -> Iterator[Session]:
        raise RuntimeError("database is down")
        yield  # pragma: no cover

    app.dependency_overrides[get_db] = broken_db
    assert quote(client, key["api_key"]) == 200
    assert quote(client, "qk_ffffffffffff_nope") == 401


def test_not_ready_and_unavailable_store_fail_closed(
    client: TestClient, auth: dict[str, str], org_id: str, auth_store: FakeAuthStore
) -> None:
    key = create_key(client, auth, org_id)
    auth_store.ready = False  # Redis lost its data: a miss would prove nothing
    not_ready = client.get("/v1/quote", headers={"Authorization": f"Bearer {key['api_key']}"})
    assert not_ready.status_code == 503
    assert not_ready.json()["error"] == "service_unavailable"
    auth_store.ready = True
    auth_store.down = True
    assert quote(client, key["api_key"]) == 503
    auth_store.down = False
    assert quote(client, key["api_key"]) == 200
