"""routine templates an Admin publishes and people adopt

Revision ID: a2c8e0f4b6d9
Revises: f0c6e8a2d4b7
Create Date: 2026-12-05

Chunk 299. `teams_task_templates`: a routine an Admin published for one company, for every
site (site_ids NULL) or for the sites listed. A template is not a routine: no row here is ever
claimed by the routine clock, and it names no owner, destination or site of its publisher.
Adopting one makes an ordinary `teams_tasks` row owned by the adopter. A new, empty table.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "a2c8e0f4b6d9"
down_revision = "f0c6e8a2d4b7"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "teams_task_templates",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("customer_code", sa.String(64),
                  sa.ForeignKey("customers.customer_code", ondelete="CASCADE"), nullable=False),
        sa.Column("company", sa.String(16), nullable=False),
        sa.Column("site_ids", postgresql.JSONB(), nullable=True),
        sa.Column("fields", postgresql.JSONB(), nullable=False),
        sa.Column("published_by", sa.String(128), nullable=False),
        sa.Column("published_by_name", sa.String(128), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("retired_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("retired_by", sa.String(128), nullable=True),
    )
    op.create_index("ix_teams_task_templates_company", "teams_task_templates",
                    ["customer_code", "company", "retired_at"])


def downgrade() -> None:
    op.drop_index("ix_teams_task_templates_company", table_name="teams_task_templates")
    op.drop_table("teams_task_templates")
