from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from sqlalchemy import DateTime, ForeignKey, Index, String, Uuid, func
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base

if TYPE_CHECKING:
    from app.models.org import Org

USABLE_STATES = ("active", "rotating_out")


def _aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)  # SQLite returns naive datetimes


class ApiKey(Base):
    """An API key. The plaintext secret is NEVER stored: only a short public
    prefix (for lookup) and an HMAC-SHA256 hex digest (for verification)."""

    __tablename__ = "api_keys"
    __table_args__ = (
        # At most one replacement per key, even if the row lock were missed (D-08, T-07).
        Index("uq_api_keys_rotated_from_id", "rotated_from_id", unique=True),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    org_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("orgs.id", ondelete="RESTRICT"), index=True
    )
    prefix: Mapped[str] = mapped_column(String(16), unique=True)
    key_hash: Mapped[str] = mapped_column(String(64), unique=True)
    label: Mapped[str | None] = mapped_column(String(128))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    # Rotation: the old key gets expires_at = now + grace.
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    rotated_from_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("api_keys.id", ondelete="SET NULL")
    )

    org: Mapped[Org] = relationship(back_populates="keys")

    def state(self, now: datetime) -> str:
        """Derived, never stored (D-26): active, rotating_out, expired or revoked."""
        if self.revoked_at is not None:
            return "revoked"
        if self.expires_at is None:
            return "active"
        return "rotating_out" if _aware(self.expires_at) > now else "expired"

    def is_usable(self, now: datetime) -> bool:
        return self.state(now) in USABLE_STATES
