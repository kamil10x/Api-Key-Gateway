import uuid
from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Query, Response
from sqlalchemy.orm import Session

from app.core.auth import require_admin
from app.core.auth_store import AuthStore, get_auth_store
from app.data.db import get_db
from app.models import ApiKey, Org, Plan
from app.schemas.admin import (
    KeyCreate,
    KeyCreated,
    KeyRotate,
    KeyRotated,
    KeyState,
    OrgCreate,
    OrgPlanChange,
    OrgRead,
    PlanCreate,
    PlanRead,
)
from app.services import key_service, org_service, plan_service

router = APIRouter(prefix="/admin", tags=["admin"], dependencies=[Depends(require_admin)])

DbSession = Annotated[Session, Depends(get_db)]
StoreDep = Annotated[AuthStore, Depends(get_auth_store)]
Limit = Annotated[int, Query(ge=1, le=200)]
Offset = Annotated[int, Query(ge=0)]


@router.post("/plans", response_model=PlanRead, status_code=201)
def create_plan(payload: PlanCreate, db: DbSession) -> Plan:
    return plan_service.create_plan(db, payload)


@router.get("/plans", response_model=list[PlanRead])
def list_plans(db: DbSession, limit: Limit = 50, offset: Offset = 0) -> list[Plan]:
    return plan_service.list_plans(db, limit, offset)


@router.post("/orgs", response_model=OrgRead, status_code=201)
def create_org(payload: OrgCreate, db: DbSession, store: StoreDep) -> Org:
    return org_service.create_org(db, store, payload)


@router.get("/orgs", response_model=list[OrgRead])
def list_orgs(db: DbSession, limit: Limit = 50, offset: Offset = 0) -> list[Org]:
    return org_service.list_orgs(db, limit, offset)


@router.put("/orgs/{org_id}/plan", response_model=OrgRead)
def change_org_plan(
    org_id: uuid.UUID, payload: OrgPlanChange, db: DbSession, store: StoreDep
) -> Org:
    return org_service.change_plan(db, store, org_id, payload.plan_id)


@router.post("/orgs/{org_id}/keys", response_model=KeyCreated, status_code=201)
def create_key(
    org_id: uuid.UUID,
    response: Response,
    db: DbSession,
    store: StoreDep,
    payload: KeyCreate | None = None,
) -> KeyCreated:
    key, full_key = key_service.create_key(db, store, org_id, payload.label if payload else None)
    response.headers["Cache-Control"] = "no-store"  # the one-time secret must not be cached
    return KeyCreated(
        key_id=key.id,
        api_key=full_key,
        prefix=key.prefix,
        org_id=key.org_id,
        label=key.label,
        created_at=key.created_at,
    )


@router.post("/keys/{key_id}/rotate", response_model=KeyRotated, status_code=201)
def rotate_key(
    key_id: uuid.UUID,
    response: Response,
    db: DbSession,
    store: StoreDep,
    payload: KeyRotate | None = None,
) -> KeyRotated:
    rotation = key_service.rotate_key(db, store, key_id, payload.grace_seconds if payload else None)
    response.headers["Cache-Control"] = "no-store"
    new = rotation.new_key
    return KeyRotated(
        key_id=new.id,
        api_key=rotation.full_key,
        prefix=new.prefix,
        org_id=new.org_id,
        label=new.label,
        created_at=new.created_at,
        rotated_from_id=rotation.old_key.id,
        old_key_expires_at=rotation.old_expires_at,
        grace_seconds=rotation.grace_seconds,
    )


@router.post("/keys/{key_id}/revoke", response_model=KeyState)
def revoke_key(key_id: uuid.UUID, db: DbSession, store: StoreDep) -> KeyState:
    key = key_service.revoke_key(db, store, key_id)
    return _key_state(key)


def _key_state(key: ApiKey) -> KeyState:
    return KeyState(
        key_id=key.id,
        org_id=key.org_id,
        prefix=key.prefix,
        label=key.label,
        state=key.state(datetime.now(UTC)),
        created_at=key.created_at,
        expires_at=key.expires_at,
        revoked_at=key.revoked_at,
        rotated_from_id=key.rotated_from_id,
    )
