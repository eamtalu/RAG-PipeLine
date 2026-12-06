"""Teams channels: a scope, posters, and the web app alerts setting

Revision ID: c7e1f3a5b9d2
Revises: b4d6f8a0c2e5
Create Date: 2026-12-06

Chunk 306a (Phase 4 Triggers). `customer_notification_channels` gains `company`, `all_sites` and
`gets_web_alerts`; every channel that exists gets `gets_web_alerts = true` from the server default,
so the web app's error alerts, Notify team and rollups keep exactly today's channels. Two tables say
which sites a channel covers and who may post there. One capability, "Post to Teams channels", that
no role holds until an Admin gives it; `manage_groups` is shown as "Manage channels".
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "c7e1f3a5b9d2"
down_revision = "b4d6f8a0c2e5"
branch_labels = None
depends_on = None

POST, POST_NAME = "post_to_teams_channels", "Post to Teams channels"


def upgrade() -> None:
    op.add_column("customer_notification_channels", sa.Column("company", sa.String(16), nullable=True))
    op.add_column("customer_notification_channels",
                  sa.Column("all_sites", sa.Boolean(), server_default="false", nullable=False))
    op.add_column("customer_notification_channels",
                  sa.Column("gets_web_alerts", sa.Boolean(), server_default="true", nullable=False))
    op.create_table(
        "notification_channel_sites",
        sa.Column("channel_id", postgresql.UUID(as_uuid=True),
                  sa.ForeignKey("customer_notification_channels.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("site_id", sa.String(16), primary_key=True))
    op.create_table(
        "notification_channel_posters",
        sa.Column("channel_id", postgresql.UUID(as_uuid=True),
                  sa.ForeignKey("customer_notification_channels.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("kind", sa.String(8), primary_key=True),
        sa.Column("value", sa.String(128), primary_key=True))
    # after manage_groups (7); a customer's cells are added on first use from matrix.yaml, all "no"
    op.execute(sa.text("INSERT INTO access_capabilities (code, name, sort_order) VALUES (:code, :name, 8) "
                       "ON CONFLICT (code) DO NOTHING").bindparams(code=POST, name=POST_NAME))
    op.execute(sa.text("UPDATE access_capabilities SET name = 'Manage channels' WHERE code = 'manage_groups'"))


def downgrade() -> None:
    op.execute(sa.text("UPDATE access_capabilities SET name = 'Make & manage own groups' WHERE code = 'manage_groups'"))
    for table in ("teams_user_capabilities", "access_role_capabilities"):
        op.execute(sa.text(f"DELETE FROM {table} WHERE capability_code = :code").bindparams(code=POST))
    op.execute(sa.text("DELETE FROM access_capabilities WHERE code = :code").bindparams(code=POST))
    op.drop_table("notification_channel_posters")
    op.drop_table("notification_channel_sites")
    for column in ("gets_web_alerts", "all_sites", "company"):
        op.drop_column("customer_notification_channels", column)
