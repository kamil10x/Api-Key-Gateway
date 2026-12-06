"""Redis-held authentication state: usable keys and per-org limits (D-09, D-11).

Redis holds exactly the keys that may authenticate; a miss means 401 and Postgres is
never queried on the request path (T-13). Postgres stays the source of truth: admin
changes are written through, and the worker rebuilds and repairs these entries.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import lru_cache
from typing import Any, Protocol

import redis

from app.core.errors import ServiceUnavailableError
from app.core.limiter import EPOCH_KEY, Limits
from app.data.redis_client import RedisClient, get_redis
from app.models import ApiKey, Org, Plan

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class KeyEntry:
    prefix: str
    key_id: uuid.UUID
    org_id: uuid.UUID
    key_hash: str
    expires_at: float | None = None  # unix seconds; None = no expiry


@dataclass(frozen=True)
class OrgEntry:
    org_id: uuid.UUID
    plan_id: uuid.UUID
    is_active: bool
    limits: Limits


@dataclass(frozen=True)
class KeyLookup:
    ready: bool  # False while meta:epoch is missing: Redis lost its data, rebuild pending
    entry: KeyEntry | None


@dataclass(frozen=True)
class AuthLookup:
    ready: bool
    entry: KeyEntry | None
    org: OrgEntry | None


_LOOKUP_AUTH_LUA = """
if redis.call('EXISTS', KEYS[1]) == 0 then
  return {0, {}, {}}
end
local k = redis.call('HGETALL', KEYS[2])
if #k == 0 then
  return {1, {}, {}}
end
local org_id = nil
for i = 1, #k, 2 do
  if k[i] == 'org_id' then
    org_id = k[i + 1]
    break
  end
end
if not org_id then
  return {1, k, {}}
end
local o = redis.call('HGETALL', 'org:' .. org_id)
return {1, k, o}
"""


def _pairs_to_dict(raw: Sequence[str]) -> dict[str, str]:
    return dict(zip(raw[0::2], raw[1::2], strict=False))


class AuthStoreUnavailableError(Exception):
    """Redis could not be read or written: callers fail closed (D-12)."""


class AuthStore(Protocol):
    def lookup_key(self, prefix: str) -> KeyLookup: ...

    def get_org(self, org_id: uuid.UUID) -> OrgEntry | None: ...

    def put_keys(self, entries: Sequence[KeyEntry]) -> None: ...

    def delete_key(self, prefix: str) -> None: ...

    def put_org(self, entry: OrgEntry) -> None: ...


def store_unavailable_error() -> ServiceUnavailableError:
    return ServiceUnavailableError(
        "service_unavailable",
        "Redis is unavailable; nothing was changed. Retry shortly.",
        headers={"Retry-After": "1"},
    )


def key_name(prefix: str) -> str:
    return f"key:{prefix}"


def org_name(org_id: uuid.UUID) -> str:
    return f"org:{org_id}"


def key_fields(entry: KeyEntry) -> dict[str, str]:
    fields = {
        "key_id": str(entry.key_id),
        "org_id": str(entry.org_id),
        "key_hash": entry.key_hash,
    }
    if entry.expires_at is not None:
        fields["expires_at"] = f"{entry.expires_at:.6f}"
    return fields


def org_fields(entry: OrgEntry) -> dict[str, str]:
    return {
        "plan_id": str(entry.plan_id),
        "rate": str(float(entry.limits.rate_per_second)),
        "burst": str(entry.limits.burst),
        "quota": str(entry.limits.monthly_quota),
        "active": "1" if entry.is_active else "0",
    }


def parse_key_fields(prefix: str, fields: dict[str, str]) -> KeyEntry:
    return KeyEntry(
        prefix=prefix,
        key_id=uuid.UUID(fields["key_id"]),
        org_id=uuid.UUID(fields["org_id"]),
        key_hash=fields["key_hash"],
        expires_at=float(fields["expires_at"]) if "expires_at" in fields else None,
    )


def parse_org_fields(org_id: uuid.UUID, fields: dict[str, str]) -> OrgEntry:
    return OrgEntry(
        org_id=org_id,
        plan_id=uuid.UUID(fields["plan_id"]),
        is_active=fields["active"] == "1",
        limits=Limits(
            rate_per_second=float(fields["rate"]),
            burst=int(fields["burst"]),
            monthly_quota=int(fields["quota"]),
        ),
    )


def queue_key(pipe: Any, entry: KeyEntry) -> None:
    """Replace the whole hash (delete first) so a removed expires_at cannot linger."""
    pipe.delete(key_name(entry.prefix))
    pipe.hset(key_name(entry.prefix), mapping=key_fields(entry))


def queue_org(pipe: Any, entry: OrgEntry) -> None:
    pipe.delete(org_name(entry.org_id))
    pipe.hset(org_name(entry.org_id), mapping=org_fields(entry))


def entry_for_key(key: ApiKey) -> KeyEntry:
    expires = key.expires_at
    if expires is not None and expires.tzinfo is None:
        expires = expires.replace(tzinfo=UTC)
    return KeyEntry(
        prefix=key.prefix,
        key_id=key.id,
        org_id=key.org_id,
        key_hash=key.key_hash,
        expires_at=None if expires is None else expires.timestamp(),
    )


def entry_for_org(org: Org, plan: Plan) -> OrgEntry:
    return OrgEntry(
        org_id=org.id,
        plan_id=plan.id,
        is_active=bool(org.is_active),
        limits=Limits(
            rate_per_second=float(plan.rate_limit_per_second),
            burst=plan.burst,
            monthly_quota=plan.monthly_quota,
        ),
    )


def utc_timestamp(dt: datetime) -> float:
    return (dt if dt.tzinfo else dt.replace(tzinfo=UTC)).timestamp()


class RedisAuthStore:
    def __init__(self, client: RedisClient) -> None:
        self._r = client
        self._lookup_auth = client.register_script(_LOOKUP_AUTH_LUA)

    def lookup_key_and_org(self, prefix: str) -> AuthLookup:
        """Single Redis round trip: epoch + key hash + org hash."""
        try:
            res: Any = self._lookup_auth(keys=[EPOCH_KEY, key_name(prefix)])
        except redis.RedisError as exc:
            raise AuthStoreUnavailableError from exc
        ready = bool(res[0])
        if not ready:
            return AuthLookup(ready=False, entry=None, org=None)
        k_fields = _pairs_to_dict(res[1])
        if not k_fields:
            return AuthLookup(ready=True, entry=None, org=None)
        try:
            entry = parse_key_fields(prefix, k_fields)
        except (KeyError, ValueError):
            log.error("corrupt auth entry for key prefix %s; the next sync repairs it", prefix)
            return AuthLookup(ready=True, entry=None, org=None)
        o_fields = _pairs_to_dict(res[2])
        if not o_fields:
            return AuthLookup(ready=True, entry=entry, org=None)
        try:
            org = parse_org_fields(entry.org_id, o_fields)
        except (KeyError, ValueError):
            log.error("corrupt org entry for %s; the next sync repairs it", entry.org_id)
            return AuthLookup(ready=True, entry=entry, org=None)
        return AuthLookup(ready=True, entry=entry, org=org)

    def lookup_key(self, prefix: str) -> KeyLookup:
        try:
            pipe = self._r.pipeline(transaction=False)  # one round trip: epoch + key entry
            pipe.exists(EPOCH_KEY)
            pipe.hgetall(key_name(prefix))
            res: Any = pipe.execute()
        except redis.RedisError as exc:
            raise AuthStoreUnavailableError from exc
        ready, fields = bool(res[0]), res[1]
        if not fields:
            return KeyLookup(ready=ready, entry=None)
        try:
            return KeyLookup(ready=ready, entry=parse_key_fields(prefix, fields))
        except (KeyError, ValueError):
            log.error("corrupt auth entry for key prefix %s; the next sync repairs it", prefix)
            return KeyLookup(ready=ready, entry=None)

    def get_org(self, org_id: uuid.UUID) -> OrgEntry | None:
        try:
            fields: Any = self._r.hgetall(org_name(org_id))
        except redis.RedisError as exc:
            raise AuthStoreUnavailableError from exc
        if not fields:
            return None
        try:
            return parse_org_fields(org_id, fields)
        except (KeyError, ValueError):
            log.error("corrupt org entry for %s; the next sync repairs it", org_id)
            return None

    def put_keys(self, entries: Sequence[KeyEntry]) -> None:
        try:
            pipe = self._r.pipeline(transaction=True)  # all entries or none
            for entry in entries:
                queue_key(pipe, entry)
            pipe.execute()
        except redis.RedisError as exc:
            raise AuthStoreUnavailableError from exc

    def delete_key(self, prefix: str) -> None:
        try:
            self._r.delete(key_name(prefix))
        except redis.RedisError as exc:
            raise AuthStoreUnavailableError from exc

    def put_org(self, entry: OrgEntry) -> None:
        try:
            pipe = self._r.pipeline(transaction=True)
            queue_org(pipe, entry)
            pipe.execute()
        except redis.RedisError as exc:
            raise AuthStoreUnavailableError from exc


@lru_cache(maxsize=1)
def get_auth_store() -> RedisAuthStore:
    return RedisAuthStore(get_redis())
