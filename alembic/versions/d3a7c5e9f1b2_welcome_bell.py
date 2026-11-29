"""the welcome bell: a notification can reach an invited person by email

Revision ID: d3a7c5e9f1b2
Revises: c1f6a4b8d0e5
Create Date: 2026-11-29

Chunk 262 (owner's design, 29 Nov 2026): a person who is invited, created or given their access
back gets eSmart Eye installed and one bell that opens Home.
- teams_notifications.object_id may be NULL: an invited person has no object id until their
  first sign-in, so the welcome reaches them by email (new column), and one of the two is kept.
- teams_notifications.user_id: the user a welcome is about, so People shows what became of it;
  removed with the user. The table is small (one row per bell), so a plain index is enough.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "d3a7c5e9f1b2"
down_revision = "c1f6a4b8d0e5"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.alter_column("teams_notifications", "object_id", existing_type=sa.String(128), nullable=True)
    op.add_column("teams_notifications", sa.Column("email", sa.String(320), nullable=True))
    op.add_column("teams_notifications",
                  sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=True))
    op.create_foreign_key("fk_teams_notifications_user", "teams_notifications", "teams_users",
                          ["user_id"], ["id"], ondelete="CASCADE")
    op.create_index("ix_teams_notifications_user", "teams_notifications", ["user_id"])
    op.create_check_constraint("ck_teams_notifications_person", "teams_notifications",
                               "object_id IS NOT NULL OR email IS NOT NULL")


def downgrade() -> None:
    op.execute("DELETE FROM teams_notifications WHERE object_id IS NULL")
    op.drop_constraint("ck_teams_notifications_person", "teams_notifications", type_="check")
    op.drop_index("ix_teams_notifications_user", table_name="teams_notifications")
    op.drop_constraint("fk_teams_notifications_user", "teams_notifications", type_="foreignkey")
    op.drop_column("teams_notifications", "user_id")
    op.drop_column("teams_notifications", "email")
    op.alter_column("teams_notifications", "object_id", existing_type=sa.String(128), nullable=False)
