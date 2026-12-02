"""Duplicate-request rules (D-14): only the LB request id de-duplicates; client keys never do."""

import uuid
from typing import Any, cast

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.core.admission import get_limiter
from app.core.limiter import STREAM_KEY, Limiter, Limits, counter_key
from app.data.redis_client import RedisClient
from tests.conftest import make_org, make_plan

pytestmark = pytest.mark.integration

ROOMY = Limits(rate_per_second=1000, burst=1000, monthly_quota=1000)


def _issue_key(client: TestClient, auth: dict[str, str], **plan: Any) -> dict[str, str]:
    p = make_plan(client, auth, **plan)
    org = make_org(client, auth, p["id"])
    resp = client.post(f"/admin/orgs/{org['id']}/keys", headers=auth, json={"label": "test"})
    assert resp.status_code == 201, resp.text
    return {"Authorization": f"Bearer {resp.json()['api_key']}"}


def test_client_idempotency_key_ignored(
    client: TestClient, auth: dict[str, str], app: FastAPI, redis_client: RedisClient
) -> None:
    limiter = Limiter(redis_client)
    app.dependency_overrides[get_limiter] = lambda: limiter
    base = _issue_key(client, auth, rate_limit_per_second=1000, burst=1000, monthly_quota=1000)
    headers = {**base, "Idempotency-Key": "same-key-forever"}
    codes = [client.get("/v1/quote", headers=headers).status_code for _ in range(50)]
    codes += [
        client.get(
            "/v1/quote", headers={**headers, "X-Request-ID": f"lb-request-{i:04d}"}
        ).status_code
        for i in range(50)
    ]
    assert codes == [200] * 100
    last = client.get("/v1/quote", headers=headers)
    assert last.headers["X-Quota-Remaining"] == "899"  # all 100 counted, plus this one


def test_lb_retry_counted_once(redis_client: RedisClient) -> None:
    org, key = uuid.uuid4(), uuid.uuid4()
    instance_a, instance_b = Limiter(redis_client), Limiter(redis_client)
    first = instance_a.admit(
        org_id=org, key_id=key, limits=ROOMY, request_id="lb-req-0001", use_idem=True
    )
    retry = instance_b.admit(  # nginx retried the same request on the other instance
        org_id=org, key_id=key, limits=ROOMY, request_id="lb-req-0001", use_idem=True
    )
    assert (first.reason, retry.reason) == ("ok", "replay")
    assert int(cast(Any, redis_client.get(counter_key(org, first.month)))) == 1
    assert redis_client.xlen(STREAM_KEY) == 1
