"""a routine saves its company and its sites

Revision ID: d4f0b6c8e2a1
Revises: c2e8a4b6d0f3
Create Date: 2026-12-05

Chunk 296. `teams_tasks` gains `company` (the WMS company the routine is about) and `site_ids`
(the fixed list of sites it reads), both saved when the routine is made. NULL, as on every
existing row, means a routine saved before this chunk, which runs as it did until it is tagged
(scripts/backfill_routine_scope.py). Two nullable columns: catalogue changes, no table rewrite.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "d4f0b6c8e2a1"
down_revision = "c2e8a4b6d0f3"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("teams_tasks", sa.Column("company", sa.String(16), nullable=True))
    op.add_column("teams_tasks", sa.Column("site_ids", JSONB, nullable=True))


def downgrade() -> None:
    op.drop_column("teams_tasks", "site_ids")
    op.drop_column("teams_tasks", "company")
