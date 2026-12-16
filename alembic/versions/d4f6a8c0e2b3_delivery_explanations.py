"""why a delivery that did not match is explained, for the Teams Deliveries page

Revision ID: d4f6a8c0e2b3
Revises: c3e5a7b9d1f2
Create Date: 2026-12-16

Chunk 358. One row per delivery of a site of a company: the reason a person chose (damaged in
transit, picked short, customer refused, driver error, other), a note, who and when. App state read
with the application's own user, not in the scoped reader's registry.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "d4f6a8c0e2b3"
down_revision = "c3e5a7b9d1f2"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "delivery_explanations",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("customer_code", sa.String(64), sa.ForeignKey("customers.customer_code", ondelete="CASCADE"),
                  nullable=False),
        sa.Column("company", sa.String(16), nullable=True),
        sa.Column("site_id", sa.String(16), nullable=False),
        sa.Column("delivery_number", sa.String(64), nullable=False),
        sa.Column("reason", sa.String(32), nullable=False),
        sa.Column("note", sa.String(300), nullable=True),
        sa.Column("explained_by", sa.String(128), nullable=False),
        sa.Column("explained_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("customer_code", "company", "site_id", "delivery_number",
                            name="uq_delivery_explanations_delivery", postgresql_nulls_not_distinct=True),
    )


def downgrade() -> None:
    op.drop_table("delivery_explanations")
