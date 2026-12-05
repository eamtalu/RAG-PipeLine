"""a forecast row can belong to one warehouse of its company

Revision ID: c2e8a4b6d0f3
Revises: b1d7f3a9c5e2
Create Date: 2026-12-05

Chunk 295. `analytics_predictions`, `analytics_forecast_series` and `analytics_forecast_accuracy`
gain `warehouse`. NULL, as on every existing row, means a forecast for the whole company (the
total, a transaction type, an item, and the per-warehouse total whose warehouse is its subject).
A value means the row is one warehouse's own forecast of an item or a transaction type
(`site_item_number`, `site_transaction_name`).

The three unique keys gain the warehouse after the company, so the same item at two warehouses
of one company keeps a row each. NULLS NOT DISTINCT keeps the existing rows unique among
themselves. Each new unique index is built CONCURRENTLY (the predictions table holds about
400,000 rows on the live server) and then swapped in for the old constraint under the same name
in one statement, so the code's `ON CONFLICT ON CONSTRAINT` never sees a moment without a key.
Adding a nullable column is a catalogue change with no table rewrite.
"""

import sqlalchemy as sa
from alembic import op

revision = "c2e8a4b6d0f3"
down_revision = "b1d7f3a9c5e2"
branch_labels = None
depends_on = None

#: table -> (the unique constraint's name, its columns after the company and the warehouse)
KEYS = {
    "analytics_predictions": ("uq_analytics_predictions_key", (
        "metric", "grain", "subject_kind", "subject", "horizon", "model_version", "target_at")),
    "analytics_forecast_series": ("uq_analytics_forecast_series_key", (
        "metric", "grain", "subject_kind", "subject")),
    "analytics_forecast_accuracy": ("uq_analytics_forecast_accuracy_key", (
        "metric", "grain", "subject_kind", "subject", "horizon", "model_version")),
}


def _swap(table: str, name: str, columns: tuple[str, ...]) -> None:
    """Build the new unique index beside the old key, then put it in the old key's place."""
    building = f"{name}_new"
    with op.get_context().autocommit_block():
        # a build that was interrupted leaves an invalid index behind; start it again from nothing
        op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {building}")
        op.execute(f"CREATE UNIQUE INDEX CONCURRENTLY {building} ON {table} "
                   f"({', '.join(columns)}) NULLS NOT DISTINCT")
    op.execute(f"ALTER TABLE {table} DROP CONSTRAINT {name}, "
               f"ADD CONSTRAINT {name} UNIQUE USING INDEX {building}")


def upgrade() -> None:
    for table in KEYS:
        op.add_column(table, sa.Column("warehouse", sa.String(64), nullable=True))
    for table, (name, rest) in KEYS.items():
        _swap(table, name, ("customer_code", "company", "warehouse", *rest))


def downgrade() -> None:
    # the rows of one warehouse go first, otherwise the same item of two warehouses would collide
    for table, (name, rest) in KEYS.items():
        op.execute(f"DELETE FROM {table} WHERE warehouse IS NOT NULL")
        _swap(table, name, ("customer_code", "company", *rest))
    for table in KEYS:
        op.drop_column(table, "warehouse")
