"""create audit_log, unique rotated_from_id

Revision ID: a91c4e7f2d38
Revises: 7d3e5a1c9b42
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "a91c4e7f2d38"
down_revision = "7d3e5a1c9b42"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "audit_log",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.Column("actor", sa.Text(), nullable=False),
        sa.Column("action", sa.Text(), nullable=False),
        sa.Column("org_id", sa.Uuid(), nullable=True),
        sa.Column("target_id", sa.Uuid(), nullable=True),
        sa.Column(
            "payload", postgresql.JSONB(), server_default=sa.text("'{}'::jsonb"), nullable=False
        ),
        sa.Column(
            "at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False
        ),
        sa.ForeignKeyConstraint(
            ["org_id"], ["orgs.id"], name=op.f("fk_audit_log_org_id_orgs"), ondelete="RESTRICT"
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_audit_log")),
    )
    op.create_index("ix_audit_log_org_id_at", "audit_log", ["org_id", "at"])
    # NULLs stay allowed any number of times; only real replacements are unique.
    op.create_index("uq_api_keys_rotated_from_id", "api_keys", ["rotated_from_id"], unique=True)


def downgrade() -> None:
    op.drop_index("uq_api_keys_rotated_from_id", table_name="api_keys")
    op.drop_index("ix_audit_log_org_id_at", table_name="audit_log")
    op.drop_table("audit_log")
