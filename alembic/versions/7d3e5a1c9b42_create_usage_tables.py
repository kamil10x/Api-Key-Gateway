"""create usage tables

Revision ID: 7d3e5a1c9b42
Revises: 29a8b6998958
"""

import sqlalchemy as sa
from alembic import op

revision = "7d3e5a1c9b42"
down_revision = "29a8b6998958"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "usage_events",
        sa.Column("stream_id", sa.Text(), nullable=False),
        sa.Column("org_id", sa.Uuid(), nullable=False),
        sa.Column("key_id", sa.Uuid(), nullable=False),
        sa.Column("request_id", sa.Text(), nullable=True),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("voided_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(
            ["org_id"], ["orgs.id"], name=op.f("fk_usage_events_org_id_orgs"), ondelete="RESTRICT"
        ),
        sa.ForeignKeyConstraint(
            ["key_id"],
            ["api_keys.id"],
            name=op.f("fk_usage_events_key_id_api_keys"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("stream_id", name=op.f("pk_usage_events")),
    )
    op.create_index(
        "ix_usage_events_org_id_occurred_at", "usage_events", ["org_id", "occurred_at"]
    )
    op.create_index("ix_usage_events_occurred_at", "usage_events", ["occurred_at"])

    op.create_table(
        "usage_hourly",
        sa.Column("org_id", sa.Uuid(), nullable=False),
        sa.Column("hour", sa.DateTime(timezone=True), nullable=False),
        sa.Column("count", sa.BigInteger(), nullable=False),
        sa.CheckConstraint("count >= 0", name=op.f("ck_usage_hourly_count_non_negative")),
        # AT TIME ZONE 'UTC' makes the check independent of the session time zone.
        sa.CheckConstraint(
            "date_trunc('hour', hour AT TIME ZONE 'UTC') = hour AT TIME ZONE 'UTC'",
            name=op.f("ck_usage_hourly_hour_is_aligned"),
        ),
        sa.ForeignKeyConstraint(
            ["org_id"], ["orgs.id"], name=op.f("fk_usage_hourly_org_id_orgs"), ondelete="RESTRICT"
        ),
        sa.PrimaryKeyConstraint("org_id", "hour", name=op.f("pk_usage_hourly")),
    )

    op.create_table(
        "usage_void_pending",
        sa.Column("admit_id", sa.Text(), nullable=False),
        sa.Column("voided_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("admit_id", name=op.f("pk_usage_void_pending")),
    )


def downgrade() -> None:
    op.drop_table("usage_void_pending")
    op.drop_table("usage_hourly")
    op.drop_index("ix_usage_events_occurred_at", table_name="usage_events")
    op.drop_index("ix_usage_events_org_id_occurred_at", table_name="usage_events")
    op.drop_table("usage_events")