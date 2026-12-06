"""GET /usage accepts a customer API key, or the admin token plus org_id (D-16, D-21)."""

from __future__ import annotations

import hmac
import uuid
from dataclasses import dataclass
from typing import Annotated

from fastapi import Depends, Header, Query
from fastapi.exceptions import RequestValidationError

from app.core.api_auth import authenticate_api_key
from app.core.auth_store import AuthStore, get_auth_store
from app.core.config import settings
from app.core.errors import ForbiddenError
from app.core.limiter import Limits


@dataclass(frozen=True)
class UsageScope:
    org_id: uuid.UUID
    # Set when the org was resolved from an API key (limits come from the Redis entry).
    # None for operators: the route then resolves them from the org entry.
    plan_id: uuid.UUID | None
    limits: Limits | None


def _bearer(authorization: str | None) -> str | None:
    if not authorization or not authorization.lower().startswith("bearer "):
        return None
    return authorization[7:].strip()


def _is_admin_token(raw: str) -> bool:
    expected = settings.admin_token.get_secret_value()
    return bool(expected) and hmac.compare_digest(raw.encode(), expected.encode())


def usage_scope(
    store: Annotated[AuthStore, Depends(get_auth_store)],
    authorization: Annotated[str | None, Header()] = None,
    org_id: Annotated[uuid.UUID | None, Query()] = None,
) -> UsageScope:
    raw = _bearer(authorization)
    if raw is not None and _is_admin_token(raw):
        if org_id is None:
            raise RequestValidationError(
                [
                    {
                        "type": "missing",
                        "loc": ("query", "org_id"),
                        "msg": "org_id is required with the admin token",
                        "input": None,
                    }
                ]
            )
        return UsageScope(org_id=org_id, plan_id=None, limits=None)

    ctx = authenticate_api_key(store, authorization)  # uniform 401, 403 org_inactive, 503
    if org_id is not None and org_id != ctx.org_id:
        # The customer's org always comes from the key, never from a parameter (D-21).
        raise ForbiddenError("forbidden", "org_id does not match the API key")
    return UsageScope(org_id=ctx.org_id, plan_id=ctx.plan_id, limits=ctx.limits)
