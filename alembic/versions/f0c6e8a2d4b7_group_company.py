"""a notification group is approved for a company

Revision ID: f0c6e8a2d4b7
Revises: e6a2c4f8b0d3
Create Date: 2026-12-05

Chunk 298. `notification_groups` gains `company`: the WMS company the group, and so its Teams
channels, is approved for. A routine's result is posted to a group only when it is that
company's and inside the group's sites. NULL on the groups made before this chunk, which
receive no routine result until an authorised person saves them again (or they are tagged with
scripts/backfill_routine_scope.py --groups). One nullable column: a catalogue change.
"""

import sqlalchemy as sa
from alembic import op

revision = "f0c6e8a2d4b7"
down_revision = "e6a2c4f8b0d3"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("notification_groups", sa.Column("company", sa.String(16), nullable=True))


def downgrade() -> None:
    op.drop_column("notification_groups", "company")
