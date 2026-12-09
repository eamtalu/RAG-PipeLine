"""each kind of issue's What to do next list, per company and site

Revision ID: b1d3f5a7c9e2
Revises: f3b5d7e9a1c4
Create Date: 2026-12-09

Chunk 324. `issue_next_steps` holds one row per step of a kind's list, for one company and either
one site or the whole company (site_id NULL). The ADVISORIES row carries the lists; a kind with no
list of its own shows the default from app/services/advisories/next_steps.py. The table is
settings, read by the mirror with the application's own user, so it is not in the scoped reader's
registry and the agent's data tools cannot read it.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "b1d3f5a7c9e2"
down_revision = "f3b5d7e9a1c4"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "issue_next_steps",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("customer_code", sa.String(64), sa.ForeignKey("customers.customer_code", ondelete="CASCADE"),
                  nullable=False),
        sa.Column("company", sa.String(16), nullable=True),
        sa.Column("site_id", sa.String(16), nullable=True),
        sa.Column("kind", sa.String(32), nullable=False),
        sa.Column("position", sa.Integer, nullable=False),
        sa.Column("title", sa.String(120), nullable=False),
        sa.Column("line", sa.String(240), nullable=True),
        sa.Column("action", sa.String(48), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_by", sa.String(128), nullable=True),
        sa.UniqueConstraint("customer_code", "company", "site_id", "kind", "position",
                            name="uq_issue_next_steps_position", postgresql_nulls_not_distinct=True),
    )


def downgrade() -> None:
    op.drop_table("issue_next_steps")
