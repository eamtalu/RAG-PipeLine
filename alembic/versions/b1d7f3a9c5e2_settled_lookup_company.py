"""settled rows and lookup values are unique per company

Revision ID: b1d7f3a9c5e2
Revises: a9c5e7f1d3b6
Create Date: 2026-12-05

Chunk 292 (v2 phase 2, stage 2e). `analytics_settled_rows` was unique on (customer_code,
settlement, key) and `analytics_lookup_values` on (customer_code, lookup, key, attribute,
valid_from). The key of both is a number the WMS gives out per company (a delivery number, a pick
line's reporting number, an item number), so two companies of one data space could not each
keep their own row.

`analytics_lookup_values` gains `company`, the WMS company of the call that told the value; NULL,
as on every existing row, means a value stored before this chunk or told by a call that named no
company. Both unique keys gain the company. NULLS NOT DISTINCT keeps the rows without one unique
among themselves. Each new unique index is built CONCURRENTLY (the lookup table holds about
290,000 rows on the live server, the settled rows about 75,000) and then swapped in for the old
constraint under the same name in one statement, so the code's `ON CONFLICT ON CONSTRAINT` never
sees a moment without a key. Adding a nullable column is a catalogue change with no table rewrite.
"""

import sqlalchemy as sa
from alembic import op

revision = "b1d7f3a9c5e2"
down_revision = "a9c5e7f1d3b6"
branch_labels = None
depends_on = None

#: table -> (the unique constraint's name, its columns before this chunk, its columns after)
KEYS = {
    "analytics_settled_rows": ("uq_analytics_settled_rows_key",
                               ("customer_code", "settlement", "key"),
                               ("customer_code", "settlement", "company", "key")),
    "analytics_lookup_values": ("uq_analytics_lookup_values_key",
                                ("customer_code", "lookup", "key", "attribute", "valid_from"),
                                ("customer_code", "company", "lookup", "key", "attribute", "valid_from")),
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
    op.add_column("analytics_lookup_values", sa.Column("company", sa.String(16), nullable=True))
    for table, (name, _before, after) in KEYS.items():
        _swap(table, name, after, nulls_not_distinct=True)


def downgrade() -> None:
    # fails, on purpose, while two companies hold a row under the same key: remove one first
    for table, (name, before, _after) in KEYS.items():
        _swap(table, name, before, nulls_not_distinct=False)
    op.drop_column("analytics_lookup_values", "company")
