"""the bell for watches, ticked by default, and quiet hours

Revision ID: c1f6a4b8d0e5
Revises: b0e5f3a7c9d4
Create Date: 2026-11-29

Chunk 255 (program step 3, slice 4b).
- watches.also_teams was never read; it becomes watches.notify_bell, the same name as on
  routines, and a new watch is ticked.
- teams_tasks.notify_bell: a new routine is ticked.
- The rows that exist keep what they have (the owner's decision of 29 Nov 2026): only the
  column defaults change, no row is updated.
- teams_notifications.hold_until: the end of the person's quiet hours for a notification that
  was queued inside them.
"""

import sqlalchemy as sa
from alembic import op

revision = "c1f6a4b8d0e5"
down_revision = "b0e5f3a7c9d4"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.alter_column("watches", "also_teams", new_column_name="notify_bell")
    op.alter_column("watches", "notify_bell", server_default=sa.text("true"))
    op.alter_column("teams_tasks", "notify_bell", server_default=sa.text("true"))
    op.add_column("teams_notifications",
                  sa.Column("hold_until", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    op.drop_column("teams_notifications", "hold_until")
    op.alter_column("teams_tasks", "notify_bell", server_default=sa.text("false"))
    op.alter_column("watches", "notify_bell", server_default=sa.text("false"))
    op.alter_column("watches", "notify_bell", new_column_name="also_teams")
