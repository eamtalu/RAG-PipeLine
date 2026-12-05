"""advisories and deliveries at risk are unique per company

Revision ID: f8b4d6e0c2a5
Revises: e7a3c5d9b1f4
Create Date: 2026-12-05

Chunk 290 (v2 phase 2, stage 2e). `advisories` was unique on (customer_code, dedup_key) and
`analytics_at_risk_deliveries` on (customer_code, delivery_number, departure_date). Both tables
have carried a `company` since chunks 229 and 231, but two companies of one data space could not
each keep a row for the same item and location, or for the same delivery number and day.

Both keys gain the company. NULLS NOT DISTINCT keeps the rows stored without a company unique
among themselves, as on the forecast and roll-up tables. Each new unique index is built
CONCURRENTLY and then swapped in for the old constraint under the same name in one statement, so
no moment passes without a key. No column is added and no row is rewritten.
"""

from alembic import op

revision = "f8b4d6e0c2a5"
down_revision = "e7a3c5d9b1f4"
branch_labels = None
depends_on = None

#: table -> (the unique constraint's name, its columns before this chunk)
KEYS = {
    "advisories": ("uq_advisories_dedup", ("customer_code", "dedup_key")),
    "analytics_at_risk_deliveries": ("uq_analytics_at_risk_deliveries_key", (
        "customer_code", "delivery_number", "departure_date")),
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
    for table, (name, columns) in KEYS.items():
        _swap(table, name, (columns[0], "company", *columns[1:]), nulls_not_distinct=True)


def downgrade() -> None:
    # fails, on purpose, while two companies hold a row under the same key: remove one first
    for table, (name, columns) in KEYS.items():
        _swap(table, name, columns, nulls_not_distinct=False)
