import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Annotated

import pytest
from fastapi import Depends, HTTPException
from fastapi.testclient import TestClient

from app.core.admission import admit_request, get_limiter
from app.core.api_auth import AuthContext, authenticate_api_key
from app.core.limiter import Admission, Limits
from app.main import app

NOW = datetime(2026, 11, 29, tzinfo=UTC)


class FakeLimiter:
    def __init__(self, reason: str = "ok") -> None:
        self.reason = reason
        self.voids: list[Admission] = []

    def admit(
        self,
        *,
        org_id: uuid.UUID,
        key_id: uuid.UUID,
        limits: Limits,
        request_id: str,
        use_idem: bool,
    ) -> Admission:
        allowed = self.reason in ("ok", "replay")
        return Admission(
            allowed=allowed,
            reason=self.reason,
            remaining=9,
            retry_after_s=0 if allowed else 1,
            stream_id="1-0" if self.reason == "ok" else "",
            month="202611",
            quota_reset_at=NOW,
            retry_at=NOW,
        )

    def void(self, admission: Admission, *, org_id: uuid.UUID, request_id: str) -> bool:
        self.voids.append(admission)
        return True


@app.get("/__voidtest")
def _voidtest(
    adm: Annotated[Admission, Depends(admit_request)], mode: str = "ok"
) -> dict[str, str]:
    if mode == "boom":
        raise RuntimeError("boom")
    if mode == "http500":
        raise HTTPException(status_code=500)
    return {"ok": "1"}


def _client(limiter: FakeLimiter) -> Iterator[TestClient]:
    ctx = AuthContext(
        org_id=uuid.uuid4(), key_id=uuid.uuid4(), plan_id=uuid.uuid4(), limits=Limits(10, 10, 100)
    )

    app.dependency_overrides[authenticate_api_key] = lambda: ctx
    app.dependency_overrides[get_limiter] = lambda: limiter
    yield TestClient(app, raise_server_exceptions=False)
    app.dependency_overrides.pop(authenticate_api_key, None)
    app.dependency_overrides.pop(get_limiter, None)


@pytest.fixture
def fake() -> FakeLimiter:
    return FakeLimiter()


def test_2xx_is_not_voided(fake: FakeLimiter) -> None:
    for c in _client(fake):
        assert c.get("/__voidtest").status_code == 200
    assert fake.voids == []


def test_http_error_is_voided_once(fake: FakeLimiter) -> None:
    for c in _client(fake):
        assert c.get("/__voidtest?mode=http500").status_code == 500
    assert len(fake.voids) == 1


def test_unhandled_exception_is_voided_once(fake: FakeLimiter) -> None:
    for c in _client(fake):
        assert c.get("/__voidtest?mode=boom").status_code == 500
    assert len(fake.voids) == 1


@pytest.mark.parametrize("reason", ["rate_limited", "quota_exceeded", "replay"])
def test_rejection_and_replays_are_not_voided(reason: str) -> None:
    limiter = FakeLimiter(reason)
    for c in _client(limiter):
        c.get("/__voidtest")
    assert limiter.voids == []
