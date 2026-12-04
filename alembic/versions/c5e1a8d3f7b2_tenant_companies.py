"""companies of a data space, and the link from a test space to its live space

Revision ID: c5e1a8d3f7b2
Revises: a7d2e9c4b1f6
Create Date: 2026-12-04

Chunk 278 (v2 phase 2, stage 2a). `tenant_companies` records each WMS company a data space's rows
carry and what an Admin decided about it (not_configured, enabled, disabled). `customers.test_of`
links a test space to the live space whose Admins may look at it. Both are new and empty: no
existing row changes and no read depends on them yet.
"""

import sqlalchemy as sa
from alembic import op

revision = "c5e1a8d3f7b2"
down_revision = "a7d2e9c4b1f6"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "tenant_companies",
        sa.Column("customer_code", sa.String(64),
                  sa.ForeignKey("customers.customer_code", ondelete="CASCADE"), primary_key=True),
        sa.Column("company", sa.String(16), primary_key=True),
        sa.Column("name", sa.String(64), nullable=True),
        sa.Column("state", sa.String(16), nullable=False, server_default="not_configured"),
        sa.Column("first_seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("reviewed_by", sa.String(128), nullable=True),
        sa.Column("reviewed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.func.now()),
        sa.CheckConstraint("state IN ('not_configured', 'enabled', 'disabled')",
                           name="ck_tenant_companies_state"),
    )
    # adding a nullable column is a catalogue change in Postgres, with no table rewrite
    op.add_column("customers", sa.Column("test_of", sa.String(64), nullable=True))
    op.create_foreign_key("fk_customers_test_of", "customers", "customers",
                          ["test_of"], ["customer_code"], ondelete="SET NULL")


def downgrade() -> None:
    op.drop_constraint("fk_customers_test_of", "customers", type_="foreignkey")
    op.drop_column("customers", "test_of")
    op.drop_table("tenant_companies")
