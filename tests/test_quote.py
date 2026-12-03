import time
import uuid
from dataclasses import replace

import pytest
from fastapi.testclient import TestClient
from httpx import Response

from tests.fakes import FakeAuthStore
from tests.helpers import make_org, make_plan


@pytest.fixture
def issued(client: TestClient, auth: dict[str, str]) -> dict[str, str]:
    org = make_org(client, auth, make_plan(client, auth)["id"])
    body = client.post(f"/admin/orgs/{org['id']}/keys", headers=auth).json()
    return {
        "org_id": org["id"],
        "key_id": body["key_id"],
        "api_key": body["api_key"],
        "prefix": body["prefix"],
    }


def call(client: TestClient, key: str | None) -> Response:
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    resp: Response = client.get("/v1/quote", headers=headers)
    return resp


def test_valid_key_gets_a_quote(client: TestClient, issued: dict[str, str]) -> None:
    resp = call(client, issued["api_key"])
    assert resp.status_code == 200
    assert {"text", "author"} <= resp.json().keys()


def test_missing_header_is_401(client: TestClient) -> None:
    assert call(client, None).status_code == 401


@pytest.mark.parametrize("bad", ["garbage", "qk_only", "qk__x", "xx_abc_def"])
def test_malformed_key_is_401(client: TestClient, bad: str) -> None:
    assert call(client, bad).status_code == 401


def test_wrong_secret_and_unknown_prefix_look_identical(
    client: TestClient, issued: dict[str, str]
) -> None:
    wrong_secret = call(client, f"qk_{issued['prefix']}_nottherealsecret")
    unknown_prefix = call(client, "qk_ffffffffffff_nottherealsecret")
    assert wrong_secret.status_code == unknown_prefix.status_code == 401
    assert wrong_secret.json() == unknown_prefix.json()


def test_revoked_key_is_401(
    client: TestClient, auth: dict[str, str], issued: dict[str, str]
) -> None:
    resp = client.post(f"/admin/keys/{issued['key_id']}/revoke", headers=auth)
    assert resp.status_code == 200
    revoked = call(client, issued["api_key"])
    wrong = call(client, f"qk_{issued['prefix']}_nottherealsecret")
    assert revoked.status_code == 401
    assert revoked.json() == wrong.json()  # a revoked key looks like any invalid key


def test_expired_key_is_401(
    client: TestClient, issued: dict[str, str], auth_store: FakeAuthStore
) -> None:
    entry = auth_store.keys[issued["prefix"]]
    auth_store.keys[issued["prefix"]] = replace(entry, expires_at=time.time() - 1)
    assert call(client, issued["api_key"]).status_code == 401


def test_future_expiry_still_works(
    client: TestClient, issued: dict[str, str], auth_store: FakeAuthStore
) -> None:
    entry = auth_store.keys[issued["prefix"]]
    auth_store.keys[issued["prefix"]] = replace(entry, expires_at=time.time() + 3600)
    assert call(client, issued["api_key"]).status_code == 200


def test_inactive_org_is_403(
    client: TestClient, issued: dict[str, str], auth_store: FakeAuthStore
) -> None:
    org_id = uuid.UUID(issued["org_id"])
    auth_store.orgs[org_id] = replace(auth_store.orgs[org_id], is_active=False)
    resp = call(client, issued["api_key"])
    assert resp.status_code == 403
    assert resp.json()["error"] == "org_inactive"


def test_admin_token_cannot_call_quote(client: TestClient, auth: dict[str, str]) -> None:
    resp = client.get("/v1/quote", headers=auth)
    assert resp.status_code == 401
