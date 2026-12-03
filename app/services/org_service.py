import uuid

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.auth_store import (
    AuthStore,
    AuthStoreUnavailableError,
    entry_for_org,
    store_unavailable_error,
)
from app.core.errors import ConflictError, NotFoundError
from app.models import Org
from app.schemas.admin import OrgCreate
from app.services import audit_service, plan_service


def create_org(db: Session, store: AuthStore, data: OrgCreate) -> Org:
    plan = plan_service.get_plan(db, data.plan_id)  # 404 if the plan is unknown
    org = Org(name=data.name, plan_id=plan.id, is_active=True)
    db.add(org)
    try:
        db.flush()
        audit_service.record(
            db,
            "org.create",
            org_id=org.id,
            target_id=org.id,
            payload={"name": org.name, "plan_id": str(plan.id)},
        )
        store.put_org(entry_for_org(org, plan))  # write-through before commit: Redis down = 503
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise ConflictError(
            "org_name_taken", f"An organization named '{data.name}' already exists"
        ) from exc
    except AuthStoreUnavailableError as exc:
        db.rollback()
        raise store_unavailable_error() from exc
    db.refresh(org)
    return org


def get_org(db: Session, org_id: uuid.UUID) -> Org:
    org = db.get(Org, org_id)
    if org is None:
        raise NotFoundError("org_not_found", "Organization does not exist")
    return org


def list_orgs(db: Session, limit: int, offset: int) -> list[Org]:
    stmt = select(Org).order_by(Org.created_at, Org.id).limit(limit).offset(offset)
    return list(db.scalars(stmt))
