"""a count finding is kept per warehouse: its dedup key names the warehouse

Revision ID: f3b5d7e9a1c4
Revises: e6c8a0b2d4f7
Create Date: 2026-12-07

Chunk 316. The stock agent now reads the latest count per company, warehouse, item and location,
so Brighton and London can each have a count gap at the same location code. Its findings' dedup
key gains the warehouse (`count:<item>:<location>:<warehouse>`), otherwise the two would share one
advisory row and the later one would overwrite the earlier one's words.

The stock agent's existing count rows (every status, so a resolved one can still be reopened with
its history) take the same key from their own `site_id`, so an open count gap keeps its row, its
acknowledgement and its announcement stamp instead of resolving and opening again as a new card.
Rows with no site keep the old key, as the agent still writes it for a count with no warehouse.

Going back strips the warehouse again; where two warehouses now hold the same item and location,
only the most recently seen row takes the old key and the other keeps the new one (the old code
then resolves it as no longer found).
"""

from alembic import op

revision = "f3b5d7e9a1c4"
down_revision = "e6c8a0b2d4f7"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        UPDATE advisories SET dedup_key = dedup_key || ':' || site_id
        WHERE agent = 'stock' AND dedup_key LIKE 'count:%' AND site_id IS NOT NULL AND site_id <> ''
          AND dedup_key NOT LIKE ('%:' || site_id)
    """)


def downgrade() -> None:
    op.execute("""
        WITH stripped AS (
            SELECT DISTINCT ON (customer_code, company, left(dedup_key, length(dedup_key) - length(site_id) - 1))
                   id, left(dedup_key, length(dedup_key) - length(site_id) - 1) AS old_key
            FROM advisories
            WHERE agent = 'stock' AND dedup_key LIKE 'count:%' AND site_id IS NOT NULL AND site_id <> ''
              AND dedup_key LIKE ('%:' || site_id)
            ORDER BY customer_code, company, left(dedup_key, length(dedup_key) - length(site_id) - 1),
                     last_seen_at DESC NULLS LAST, id
        )
        UPDATE advisories a SET dedup_key = s.old_key
        FROM stripped s
        WHERE a.id = s.id
          AND NOT EXISTS (SELECT 1 FROM advisories o WHERE o.customer_code = a.customer_code
                          AND o.company IS NOT DISTINCT FROM a.company AND o.dedup_key = s.old_key)
    """)
