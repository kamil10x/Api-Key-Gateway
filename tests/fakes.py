import uuid
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

from app.core.auth_store import AuthStoreUnavailableError, KeyEntry, KeyLookup, OrgEntry
from app.core.limiter import (
    Admission,
    LimiterUnavailableError,
    Limits,
    month_label,
    next_month_start,
)


def make_admission(**overrides: Any) -> Admission:
    base: dict[str, Any] = {
        "allowed": True,
        "reason": "ok",
        "remaining": 99,
        "retry_after_s": 0,
        "stream_id": "1-0",
        "month": "202611",
        "quota_reset_at": datetime(2026, 12, 1, tzinfo=UTC),
        "retry_at": datetime(2026, 11, 28, 12, 0, 2, tzinfo=UTC),
    }
    return Admission(**{**base, **overrides})


class AllowAllLimiter:
    """Default in unit tests so they need no Redis."""

    def admit(
        self,
        *,
        org_id: uuid.UUID,
        key_id: uuid.UUID,
        limits: Limits,
        request_id: str,
        use_idem: bool,
    ) -> Admission:
        now = datetime.now(UTC)
        return make_admission(
            remaining=limits.monthly_quota - 1,
            month=month_label(now),
            quota_reset_at=next_month_start(now),
            retry_at=now,
        )

    def void(self, admission: Admission, *, org_id: uuid.UUID, request_id: str) -> bool:
        return False


class ScriptedLimiter:
    def __init__(self, admission: Admission) -> None:
        self.admission = admission
        self.calls = 0

    def admit(
        self,
        *,
        org_id: uuid.UUID,
        key_id: uuid.UUID,
        limits: Limits,
        request_id: str,
        use_idem: bool,
    ) -> Admission:
        self.calls += 1
        return self.admission

    def void(self, admission: Admission, *, org_id: uuid.UUID, request_id: str) -> bool:
        return False


class UnavailableLimiter:
    def admit(
        self,
        *,
        org_id: uuid.UUID,
        key_id: uuid.UUID,
        limits: Limits,
        request_id: str,
        use_idem: bool,
    ) -> Admission:
        raise LimiterUnavailableError

    def void(self, admission: Admission, *, org_id: uuid.UUID, request_id: str) -> bool:
        raise LimiterUnavailableError


class FakeAuthStore:
    """In-memory AuthStore: unit tests need no Redis. Flip .ready / .down to simulate failures."""

    def __init__(self) -> None:
        self.keys: dict[str, KeyEntry] = {}
        self.orgs: dict[uuid.UUID, OrgEntry] = {}
        self.ready = True
        self.down = False

    def _check(self) -> None:
        if self.down:
            raise AuthStoreUnavailableError

    def lookup_key(self, prefix: str) -> KeyLookup:
        self._check()
        return KeyLookup(ready=self.ready, entry=self.keys.get(prefix))

    def get_org(self, org_id: uuid.UUID) -> OrgEntry | None:
        self._check()
        return self.orgs.get(org_id)

    def put_keys(self, entries: Sequence[KeyEntry]) -> None:
        self._check()
        for entry in entries:
            self.keys[entry.prefix] = entry

    def delete_key(self, prefix: str) -> None:
        self._check()
        self.keys.pop(prefix, None)

    def put_org(self, entry: OrgEntry) -> None:
        self._check()
        self.orgs[entry.org_id] = entry


class FakeUsageCounter:
    """In-memory stand-in for the Redis monthly counter."""

    def __init__(self) -> None:
        self.used: dict[uuid.UUID, int] = {}
        self.unavailable = False

    def month_used(self, org_id: uuid.UUID, now: datetime) -> int:
        if self.unavailable:
            raise LimiterUnavailableError
        return self.used.get(org_id, 0)
