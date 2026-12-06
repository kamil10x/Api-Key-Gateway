import logging
import time
import uuid
from dataclasses import dataclass
from functools import lru_cache
from typing import Annotated

from fastapi import Depends, Header

from app.core.auth_store import (
    AuthStore,
    AuthStoreUnavailableError,
    RedisAuthStore,
    get_auth_store,
)
from app.core.errors import ForbiddenError, ServiceUnavailableError, UnauthorizedError
from app.core.keys import hash_secret, parse_key, verify_key
from app.core.limiter import Limits

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class AuthContext:
    org_id: uuid.UUID
    key_id: uuid.UUID
    plan_id: uuid.UUID
    limits: Limits


@lru_cache(maxsize=1)
def _dummy_hash() -> str:
    return hash_secret("timing-equaliser")


def _invalid() -> UnauthorizedError:
    # Same body for every failure so callers can't tell which part was wrong.
    return UnauthorizedError(
        "invalid_api_key",
        "Missing or invalid API key",
        headers={"WWW-Authenticate": "Bearer"},
    )


def _unavailable() -> ServiceUnavailableError:
    return ServiceUnavailableError(
        "service_unavailable",
        "Authentication state unavailable, retry shortly",
        headers={"Retry-After": "1"},
    )


def authenticate_api_key(
    store: Annotated[AuthStore, Depends(get_auth_store)],
    authorization: Annotated[str | None, Header()] = None,
) -> AuthContext:
    """Redis-only (D-09): Postgres is never queried on the request path (T-08, T-13)."""
    if not authorization or not authorization.lower().startswith("bearer "):
        raise _invalid()
    raw = authorization[7:].strip()
    parsed = parse_key(raw)
    if parsed is None:
        raise _invalid()
    prefix, _ = parsed

    if isinstance(store, RedisAuthStore):
        try:
            full = store.lookup_key_and_org(prefix)
        except AuthStoreUnavailableError as exc:
            raise _unavailable() from exc
        if not full.ready:  # Redis lost its data: not rebuilt yet, so a miss proves nothing
            raise _unavailable()

        entry = full.entry
        if entry is None:
            verify_key(raw, _dummy_hash())  # burn equal HMAC time for unknown prefixes
            raise _invalid()
        if not verify_key(raw, entry.key_hash):
            raise _invalid()
        if entry.expires_at is not None and entry.expires_at <= time.time():
            raise _invalid()  # rotating_out key past its grace window: exact, no timer needed
        org = full.org
    else:
        try:
            lookup = store.lookup_key(prefix)
        except AuthStoreUnavailableError as exc:
            raise _unavailable() from exc
        if not lookup.ready:
            raise _unavailable()

        entry = lookup.entry
        if entry is None:
            verify_key(raw, _dummy_hash())
            raise _invalid()
        if not verify_key(raw, entry.key_hash):
            raise _invalid()
        if entry.expires_at is not None and entry.expires_at <= time.time():
            raise _invalid()

        try:
            org = store.get_org(entry.org_id)
        except AuthStoreUnavailableError as exc:
            raise _unavailable() from exc

    if org is None:  # key entry without org entry: inconsistent, the worker sync repairs it
        log.error("org entry missing for key %s", entry.key_id)
        raise _unavailable()
    if not org.is_active:
        raise ForbiddenError("org_inactive", "Organization is disabled")

    return AuthContext(
        org_id=org.org_id,
        key_id=entry.key_id,
        plan_id=org.plan_id,
        limits=org.limits,
    )
