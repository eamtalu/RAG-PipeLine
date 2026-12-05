"""the demand forecast is made per company: a company on its four tables

Revision ID: e7a3c5d9b1f4
Revises: d6f2b9e4a1c3
Create Date: 2026-12-05

Chunk 284 (v2 phase 2, stage 2d). `analytics_predictions`, `analytics_forecast_series`,
`analytics_forecast_accuracy` and `analytics_forecast_runs` gain `company`, the WMS company the
row was forecast for. NULL, as on every existing row, means the forecast of a whole data space,
made before this chunk or for a space that has no company recorded.

The three unique keys gain the company, so two companies of one data space keep their own row
for the same subject and day. NULLS NOT DISTINCT keeps the old rows unique among themselves, as
the roll-up tables do. Each new unique index is built CONCURRENTLY (the predictions table is
about 430 MB on the live server) and then swapped in for the old constraint under the same name
in one statement, so the code's `ON CONFLICT ON CONSTRAINT` never sees a moment without a key.
Adding a nullable column is a catalogue change with no table rewrite.
"""

import sqlalchemy as sa
from alembic import op

revision = "e7a3c5d9b1f4"
down_revision = "d6f2b9e4a1c3"
branch_labels = None
depends_on = None

TABLES = ("analytics_predictions", "analytics_forecast_series", "analytics_forecast_accuracy",
          "analytics_forecast_runs")
#: table -> (the unique constraint's name, its columns before this chunk)
KEYS = {
    "analytics_predictions": ("uq_analytics_predictions_key", (
        "customer_code", "metric", "grain", "subject_kind", "subject", "horizon", "model_version",
        "target_at")),
    "analytics_forecast_series": ("uq_analytics_forecast_series_key", (
        "customer_code", "metric", "grain", "subject_kind", "subject")),
    "analytics_forecast_accuracy": ("uq_analytics_forecast_accuracy_key", (
        "customer_code", "metric", "grain", "subject_kind", "subject", "horizon", "model_version")),
}


def _swap(table: str, name: str, columns: tuple[str, ...], *, nulls_not_distinct: bool) -> None:
    """Build the new unique index beside the old key, then put it in the old key's place."""
    building = f"{name}_new"
    nulls = " NULLS NOT DISTINCT" if nulls_not_distinct else ""
    with op.get_context().autocommit_block():
        # a build that was interrupted leaves an invalid index behind; start it again from nothing
        op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {building}")
        op.execute(f"CREATE UNIQUE INDEX CONCURRENTLY {building} ON {table} "
                   f"({', '.join(columns)}){nulls}")
    op.execute(f"ALTER TABLE {table} DROP CONSTRAINT {name}, "
               f"ADD CONSTRAINT {name} UNIQUE USING INDEX {building}")


def upgrade() -> None:
    for table in TABLES:
        op.add_column(table, sa.Column("company", sa.String(16), nullable=True))
    for table, (name, columns) in KEYS.items():
        _swap(table, name, (columns[0], "company", *columns[1:]), nulls_not_distinct=True)


def downgrade() -> None:
    # fails, on purpose, while two companies hold a row for the same subject: remove one first
    for table, (name, columns) in KEYS.items():
        _swap(table, name, columns, nulls_not_distinct=False)
    for table in TABLES:
        op.drop_column(table, "company")
