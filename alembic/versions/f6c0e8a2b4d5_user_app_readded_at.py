"""when an Admin last re-added eSmart Eye for a person

Revision ID: f6c0e8a2b4d5
Revises: e4b8d6f0a2c3
Create Date: 2026-12-01

Chunk 266 (owner's decision of 1 Dec 2026): after "Re-add app and notify", the person sees the pin
screen again on their next open. teams_users.app_readded_at keeps the moment; the page compares it
with when the person last confirmed the pin screen (preference app.pin_tip_seen_at). Adding a
nullable column is a catalogue change in Postgres, with no table rewrite.
"""

import sqlalchemy as sa
from alembic import op

revision = "f6c0e8a2b4d5"
down_revision = "e4b8d6f0a2c3"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("teams_users", sa.Column("app_readded_at", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    op.drop_column("teams_users", "app_readded_at")
