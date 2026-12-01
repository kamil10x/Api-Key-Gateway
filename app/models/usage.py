from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import BigInteger, CheckConstraint, DateTime, ForeignKey, Index, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class UsageEvent(Base):
    """One row per admitted request. PK is the Redis stream id (idempotent insert)."""

    __tablename__ = "usage_events"
    __table_args__ = (
        Index("ix_usage_events_org_id_occurred_at", "org_id", "occurred_at"),
        Index("ix_usage_events_occurred_at", "occurred_at"),
    )

    stream_id: Mapped[str] = mapped_column(Text, primary_key=True)
    org_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("orgs.id", ondelete="RESTRICT"))
    key_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("api_keys.id", ondelete="RESTRICT"))
    request_id: Mapped[str | None] = mapped_column(Text)
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    voided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class UsageHourly(Base):
    """Admitted and not voided requests per org and UTC hour."""

    __tablename__ = "usage_hourly"
    __table_args__ = (CheckConstraint("count >= 0", name="count_non_negative"),)

    org_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("orgs.id", ondelete="RESTRICT"), primary_key=True
    )
    hour: Mapped[datetime] = mapped_column(DateTime(timezone=True), primary_key=True)
    count: Mapped[int] = mapped_column(BigInteger)


class UsageVoidPending(Base):
    """A void that arrived before its admit; consumed when the admit is inserted."""

    __tablename__ = "usage_void_pending"

    admit_id: Mapped[str] = mapped_column(Text, primary_key=True)
    voided_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
