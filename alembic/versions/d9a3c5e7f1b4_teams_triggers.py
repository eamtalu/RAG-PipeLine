"""check triggers, their firings, and a routine's chosen Teams channel

Revision ID: d9a3c5e7f1b4
Revises: c7e1f3a5b9d2
Create Date: 2026-12-06

Chunk 306c (Phase 4 Triggers). `teams_triggers`: a person's rule for one of the four issue-based
checks (severity, days, sites, Notify me, one channel). `teams_trigger_firings`: one row per trigger
and issue (unique), so a trigger never tells anyone twice. `teams_tasks.target_channel_id`: the one
channel a scheduled report posts to; old routines keep `target_group_id`.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "d9a3c5e7f1b4"
down_revision = "c7e1f3a5b9d2"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "teams_triggers",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("customer_code", sa.String(64), sa.ForeignKey("customers.customer_code", ondelete="CASCADE"),
                  nullable=False),
        sa.Column("company", sa.String(16), nullable=True),
        sa.Column("owner_object_id", sa.String(128), nullable=False),
        sa.Column("check_id", sa.String(32), nullable=False),
        sa.Column("min_severity", sa.String(8), server_default="high", nullable=False),
        sa.Column("days", sa.String(8), server_default="any", nullable=False),
        sa.Column("all_sites", sa.Boolean(), server_default="false", nullable=False),
        sa.Column("site_ids", postgresql.JSONB(), server_default="[]", nullable=False),
        sa.Column("notify_me", sa.Boolean(), server_default="true", nullable=False),
        sa.Column("channel_id", postgresql.UUID(as_uuid=True),
                  sa.ForeignKey("customer_notification_channels.id", ondelete="SET NULL"), nullable=True),
        sa.Column("enabled", sa.Boolean(), server_default="true", nullable=False),
        sa.Column("created_by", sa.String(128), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False))
    op.create_index("ix_teams_triggers_owner", "teams_triggers", ["customer_code", "owner_object_id"])
    op.create_table(
        "teams_trigger_firings",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("trigger_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("teams_triggers.id", ondelete="CASCADE"),
                  nullable=False),
        sa.Column("customer_code", sa.String(64), nullable=False),
        sa.Column("advisory_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("owner_object_id", sa.String(128), nullable=False),
        sa.Column("channel_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("bell", sa.String(16), nullable=False),
        sa.Column("post", sa.String(16), nullable=False),
        sa.Column("reason", sa.String(300), nullable=True),
        sa.Column("fired_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("trigger_id", "advisory_id", name="uq_teams_trigger_firings_issue"))
    op.create_index("ix_teams_trigger_firings_pool", "teams_trigger_firings",
                    ["owner_object_id", "channel_id", "fired_at"])
    op.add_column("teams_tasks", sa.Column(
        "target_channel_id", postgresql.UUID(as_uuid=True),
        sa.ForeignKey("customer_notification_channels.id", ondelete="SET NULL"), nullable=True))


def downgrade() -> None:
    op.drop_column("teams_tasks", "target_channel_id")
    op.drop_index("ix_teams_trigger_firings_pool", table_name="teams_trigger_firings")
    op.drop_table("teams_trigger_firings")
    op.drop_index("ix_teams_triggers_owner", table_name="teams_triggers")
    op.drop_table("teams_triggers")
