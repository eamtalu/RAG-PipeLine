"""a watch is kept per site, and its events say which site and company

Revision ID: e6c8a0b2d4f7
Revises: d9a3c5e7f1b4
Create Date: 2026-12-06

Chunk 313. The same product, location or zone can be watched once at Brighton and once at London,
so the partial unique index on active watches gains `site_id` (NULLS NOT DISTINCT keeps the watches
stored before this chunk, which have no site, unique among themselves; a no-site watch and a
Brighton watch of the same item are two rows). `watch_events` gains `site_id` and `company`, the
site and company of the watch the change belongs to, so a view can list its own changes.

No backfill: an old watch with no site is never silently given one. The new index is built
CONCURRENTLY beside the old one, then the old one is dropped and the new one takes its name, as in
a9c5e7f1d3b6. Adding nullable columns is a catalogue change with no table rewrite.
"""

import sqlalchemy as sa
from alembic import op

revision = "e6c8a0b2d4f7"
down_revision = "d9a3c5e7f1b4"
branch_labels = None
depends_on = None

NAME = "uq_watches_active"
OLD = ("customer_code", "owner_object_id", "company", "kind", "entity_id")
NEW = ("customer_code", "owner_object_id", "company", "site_id", "kind", "entity_id")


def _swap(columns: tuple[str, ...]) -> None:
    """Build the new unique index beside the old one, then give it the old one's name."""
    building = f"{NAME}_new"
    with op.get_context().autocommit_block():
        # a build that was interrupted leaves an invalid index behind; start it again from nothing
        op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {building}")
        op.execute(f"CREATE UNIQUE INDEX CONCURRENTLY {building} ON watches "
                   f"({', '.join(columns)}) NULLS NOT DISTINCT WHERE status = 'active'")
    op.execute(f"DROP INDEX {NAME}")
    op.execute(f"ALTER INDEX {building} RENAME TO {NAME}")


def upgrade() -> None:
    op.add_column("watch_events", sa.Column("site_id", sa.String(16), nullable=True))
    op.add_column("watch_events", sa.Column("company", sa.String(16), nullable=True))
    _swap(NEW)


def downgrade() -> None:
    # fails, on purpose, while a person holds an active watch on the same thing at two sites
    _swap(OLD)
    op.drop_column("watch_events", "company")
    op.drop_column("watch_events", "site_id")
