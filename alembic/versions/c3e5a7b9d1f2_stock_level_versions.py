"""a version per site's stock level settings, so an older LEVELS row never overwrites a newer one

Revision ID: c3e5a7b9d1f2
Revises: a8c0e2f4b6d3
Create Date: 2026-12-15

Chunk 336e (Codex review of edge step 158). Every save or reset of a site's stock levels moves its
counter on in the same transaction; the LEVELS row carries it as the envelope's source_version, and
the edge's table refuses a row older than the one it holds. App state read with the application's
own user, not in the scoped reader's registry.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "c3e5a7b9d1f2"
down_revision = "a8c0e2f4b6d3"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "stock_level_versions",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("customer_code", sa.String(64), sa.ForeignKey("customers.customer_code", ondelete="CASCADE"),
                  nullable=False),
        sa.Column("company", sa.String(16), nullable=True),
        sa.Column("site_id", sa.String(16), nullable=False),
        sa.Column("version", sa.Integer, nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("customer_code", "company", "site_id", name="uq_stock_level_versions_site",
                            postgresql_nulls_not_distinct=True),
    )


def downgrade() -> None:
    op.drop_table("stock_level_versions")
