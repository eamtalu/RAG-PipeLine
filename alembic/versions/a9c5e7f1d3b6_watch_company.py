"""a watch belongs to a company

Revision ID: a9c5e7f1d3b6
Revises: f8b4d6e0c2a5
Create Date: 2026-12-05

Chunk 290 (v2 phase 2, stage 2e). `watches` gains `company`, the WMS company that was the data
space's enabled one when the watch was added, because the delivery, route or location a watch
names is a company's own. NULL, as on every existing row, means a watch stored before this
chunk, or one of a data space with no company recorded.

The partial unique index on active watches gains the company (NULLS NOT DISTINCT keeps the
existing rows unique among themselves). The new index is built CONCURRENTLY beside the old one,
then the old one is dropped and the new one takes its name. Adding a nullable column is a
catalogue change with no table rewrite.
"""

import sqlalchemy as sa
from alembic import op

revision = "a9c5e7f1d3b6"
down_revision = "f8b4d6e0c2a5"
branch_labels = None
depends_on = None

NAME = "uq_watches_active"
OLD = ("customer_code", "owner_object_id", "kind", "entity_id")
NEW = ("customer_code", "owner_object_id", "company", "kind", "entity_id")


def _swap(columns: tuple[str, ...], *, nulls_not_distinct: bool) -> None:
    """Build the new unique index beside the old one, then give it the old one's name."""
    building = f"{NAME}_new"
    nulls = " NULLS NOT DISTINCT" if nulls_not_distinct else ""
    with op.get_context().autocommit_block():
        # a build that was interrupted leaves an invalid index behind; start it again from nothing
        op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {building}")
        op.execute(f"CREATE UNIQUE INDEX CONCURRENTLY {building} ON watches "
                   f"({', '.join(columns)}){nulls} WHERE status = 'active'")
    op.execute(f"DROP INDEX {NAME}")
    op.execute(f"ALTER INDEX {building} RENAME TO {NAME}")


def upgrade() -> None:
    op.add_column("watches", sa.Column("company", sa.String(16), nullable=True))
    _swap(NEW, nulls_not_distinct=True)


def downgrade() -> None:
    # fails, on purpose, while a person holds an active watch on the same thing in two companies
    _swap(OLD, nulls_not_distinct=False)
    op.drop_column("watches", "company")
