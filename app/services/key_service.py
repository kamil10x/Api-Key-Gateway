import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.auth_store import (
    AuthStore,
    AuthStoreUnavailableError,
    entry_for_key,
    store_unavailable_error,
)
from app.core.config import settings
from app.core.errors import AppError, ConflictError, NotFoundError
from app.core.keys import generate_key
from app.models import ApiKey
from app.schemas.admin import MAX_GRACE_SECONDS
from app.services import audit_service, org_service

_MAX_ATTEMPTS = 3


@dataclass(frozen=True)
class Rotation:
    new_key: ApiKey
    full_key: str  # plaintext of the replacement, shown once
    old_key: ApiKey
    old_expires_at: datetime
    grace_seconds: int


def _lock_key(db: Session, key_id: uuid.UUID) -> ApiKey:
    """Load a key under a row lock: rotate and revoke serialize on it (D-08)."""
    key = db.execute(
        select(ApiKey).where(ApiKey.id == key_id).with_for_update()
    ).scalar_one_or_none()
    if key is None:
        raise NotFoundError("key_not_found", "API key does not exist")
    return key


def create_key(
    db: Session, store: AuthStore, org_id: uuid.UUID, label: str | None
) -> tuple[ApiKey, str]:
    """Create a key and return (row, plaintext). The plaintext exists only in
    this return value: it is never stored or logged."""
    org = org_service.get_org(db, org_id)
    if not org.is_active:
        raise ConflictError("org_inactive", "Cannot create keys for an inactive organization")
    org_pk = org.id

    for _ in range(_MAX_ATTEMPTS):  # a prefix collision (48 bits) is vanishingly rare
        generated = generate_key()
        key = ApiKey(
            org_id=org_pk,
            prefix=generated.prefix,
            key_hash=generated.key_hash,
            label=label,
        )
        db.add(key)
        try:
            db.flush()
        except IntegrityError:
            db.rollback()
            continue
        audit_service.record(
            db,
            "key.create",
            org_id=org_pk,
            target_id=key.id,
            payload={"prefix": key.prefix, "label": label},
        )
        try:
            store.put_keys([entry_for_key(key)])  # Redis before commit: failure leaves no trace
        except AuthStoreUnavailableError as exc:
            db.rollback()
            raise store_unavailable_error() from exc
        db.commit()
        db.refresh(key)
        return key, generated.full_key

    raise RuntimeError("could not allocate a unique key prefix")


def rotate_key(
    db: Session, store: AuthStore, key_id: uuid.UUID, grace_seconds: int | None
) -> Rotation:
    old = _lock_key(db, key_id)
    now = datetime.now(UTC)
    state = old.state(now)
    if state != "active":
        raise ConflictError(
            "key_not_active", f"Only active keys can be rotated (this key is {state})"
        )
    org = org_service.get_org(db, old.org_id)
    if not org.is_active:
        raise ConflictError("org_inactive", "Cannot rotate keys of an inactive organization")

    requested = grace_seconds if grace_seconds is not None else settings.rotation_grace_seconds
    grace = max(1, min(requested, MAX_GRACE_SECONDS))
    expires_at = now + timedelta(seconds=grace)

    old_org, old_id, old_label = old.org_id, old.id, old.label
    generated = generate_key()
    new = ApiKey(
        org_id=old_org,
        prefix=generated.prefix,
        key_hash=generated.key_hash,
        label=old_label,
        rotated_from_id=old_id,
    )
    db.add(new)
    old.expires_at = expires_at
    try:
        db.flush()
    except IntegrityError as exc:  # the unique index on rotated_from_id is the last line of defence
        db.rollback()
        raise ConflictError(
            "rotation_conflict", "This key was just rotated; check its state and retry"
        ) from exc
    audit_service.record(
        db,
        "key.rotate",
        org_id=old_org,
        target_id=old_id,
        payload={
            "old_prefix": old.prefix,
            "new_key_id": str(new.id),
            "new_prefix": new.prefix,
            "grace_seconds": grace,
        },
    )
    try:
        # Both entries in one MULTI, before commit: Redis down = nothing changed, safe to retry.
        store.put_keys([entry_for_key(new), entry_for_key(old)])
    except AuthStoreUnavailableError as exc:
        db.rollback()
        raise store_unavailable_error() from exc
    db.commit()
    db.refresh(new)
    return Rotation(
        new_key=new,
        full_key=generated.full_key,
        old_key=old,
        old_expires_at=expires_at,
        grace_seconds=grace,
    )


def revoke_key(db: Session, store: AuthStore, key_id: uuid.UUID) -> ApiKey:
    """Revoke immediately. Idempotent: repeating it repeats the Redis delete (D-09)."""
    key = _lock_key(db, key_id)
    prefix = key.prefix
    if key.revoked_at is None:
        key.revoked_at = datetime.now(UTC)
        audit_service.record(
            db, "key.revoke", org_id=key.org_id, target_id=key.id, payload={"prefix": prefix}
        )
    db.commit()  # also releases the row lock when nothing changed
    try:
        store.delete_key(prefix)
    except AuthStoreUnavailableError as exc:
        raise AppError(
            "redis_update_failed",
            "The key is revoked in Postgres but the Redis update failed; repeat this request",
        ) from exc
    return key
