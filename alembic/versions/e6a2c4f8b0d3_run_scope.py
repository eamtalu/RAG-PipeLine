"""a routine's run records the company and the sites it read

Revision ID: e6a2c4f8b0d3
Revises: d4f0b6c8e2a1
Create Date: 2026-12-05

Chunk 297. `teams_task_runs` gains `company` and `site_ids`: the scope a run was allowed to read,
decided once when it started. The result is listed and labelled with it whatever the dashboard
shows later, and a delivery is checked against it. NULL on the runs made before this chunk.
Two nullable columns: catalogue changes, no table rewrite.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "e6a2c4f8b0d3"
down_revision = "d4f0b6c8e2a1"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("teams_task_runs", sa.Column("company", sa.String(16), nullable=True))
    op.add_column("teams_task_runs", sa.Column("site_ids", JSONB, nullable=True))


def downgrade() -> None:
    op.drop_column("teams_task_runs", "site_ids")
    op.drop_column("teams_task_runs", "company")
