import uuid
from typing import Any

from sqlalchemy.orm import Session

from app.models import AuditLog


def record(
    db: Session,
    action: str,
    *,
    org_id: uuid.UUID | None = None,
    target_id: uuid.UUID | None = None,
    payload: dict[str, Any] | None = None,
) -> None:
    """Add an audit row to the caller's transaction. Never pass keys, secrets or hashes."""
    db.add(
        AuditLog(
            actor="admin", action=action, org_id=org_id, target_id=target_id, payload=payload or {}
        )
    )
