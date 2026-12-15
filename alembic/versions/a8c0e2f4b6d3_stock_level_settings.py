"""stock level settings per site and item, the gaps not raised, and the capability to set them

Revision ID: a8c0e2f4b6d3
Revises: f4a6c8e0b2d1
Create Date: 2026-12-15

Chunk 336. `stock_level_settings` holds one number that decides a stock level (a size limit, a
noise rule or a release limit) for a site or for one item at a site; anything not stored is the
default in app/services/advisories/levels.py. `stock_not_raised` holds the gaps and items the rules
hid, with the reason, replaced after each complete stock run. Both are settings and app state read
with the application's own user, so they are not in the scoped reader's registry and the agent's
data tools cannot read them. The capability `set_stock_levels` lets a role change the settings;
a customer's cells are added on first use from matrix.yaml.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "a8c0e2f4b6d3"
down_revision = "f4a6c8e0b2d1"
branch_labels = None
depends_on = None

CAPABILITY, NAME = "set_stock_levels", "Set stock levels"


def upgrade() -> None:
    op.create_table(
        "stock_level_settings",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("customer_code", sa.String(64), sa.ForeignKey("customers.customer_code", ondelete="CASCADE"),
                  nullable=False),
        sa.Column("company", sa.String(16), nullable=True),
        sa.Column("site_id", sa.String(16), nullable=False),
        sa.Column("item_number", sa.String(128), nullable=True),
        sa.Column("setting", sa.String(32), nullable=False),
        sa.Column("value", sa.Numeric(14, 4), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_by", sa.String(128), nullable=True),
        sa.UniqueConstraint("customer_code", "company", "site_id", "item_number", "setting",
                            name="uq_stock_level_settings_scope", postgresql_nulls_not_distinct=True),
    )
    op.create_table(
        "stock_not_raised",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("customer_code", sa.String(64), sa.ForeignKey("customers.customer_code", ondelete="CASCADE"),
                  nullable=False),
        sa.Column("company", sa.String(16), nullable=True),
        sa.Column("site_id", sa.String(16), nullable=True),
        sa.Column("kind", sa.String(32), nullable=False),
        sa.Column("item_number", sa.String(128), nullable=False),
        sa.Column("location", sa.Text, nullable=True),
        sa.Column("figures", postgresql.JSONB, nullable=False),
        sa.Column("reason", sa.String(240), nullable=False),
        sa.Column("nearness", sa.Float, nullable=False),
        sa.Column("judged_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_stock_not_raised_customer_site", "stock_not_raised", ["customer_code", "company", "site_id"])
    op.execute(sa.text("INSERT INTO access_capabilities (code, name, sort_order) VALUES (:code, :name, 10) "
                       "ON CONFLICT (code) DO NOTHING").bindparams(code=CAPABILITY, name=NAME))


def downgrade() -> None:
    for table in ("teams_user_capabilities", "access_role_capabilities"):
        op.execute(sa.text(f"DELETE FROM {table} WHERE capability_code = :code").bindparams(code=CAPABILITY))
    op.execute(sa.text("DELETE FROM access_capabilities WHERE code = :code").bindparams(code=CAPABILITY))
    op.drop_index("ix_stock_not_raised_customer_site", table_name="stock_not_raised")
    op.drop_table("stock_not_raised")
    op.drop_table("stock_level_settings")
