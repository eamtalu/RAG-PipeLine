"""declare the item pack lookup for every logspace that names its items

Revision ID: a3c9e5f7b2d4
Revises: de460fa145ad
Create Date: 2026-12-14

Chunk 334. A count gap is judged by its size in the item's own unit (Issues severity program,
14 Dec 2026). The "item description" lookup already learns each item's basic unit; what one case
holds is told only by the pick-line details call (`resp.AltUOM`, `resp.ConversionFactor`,
`resp.PackDescription`). This declares an "item pack" lookup with those three attributes for
every logspace that has an "item description" lookup, so every installation gets it on upgrade.
Data only, no schema change. A logspace that already has an "item pack" lookup keeps its own,
edited or switched off. Fill it from the stored facts with POST /lookups/item pack/backfill.
"""

import json

import sqlalchemy as sa
from alembic import op

revision = "a3c9e5f7b2d4"
down_revision = "de460fa145ad"
branch_labels = None
depends_on = None

#: who the declared rows name as their maker, so the downgrade removes exactly those
DECLARED_BY = "migration:chunk334"
NAME = "item pack"
SOURCE_METHOD = "GetPickLineExtraDetails"
#: attribute -> the response field that tells it; a supplier's new box size replaces the old one,
#: and the lookup keeps when each value held, so an old gap is still judged with the old box
FIELDS = {"alt_uom": "resp.AltUOM", "conversion_factor": "resp.ConversionFactor",
          "pack": "resp.PackDescription"}
ATTRIBUTES = [
    {"name": name, "stable": True, "on_conflict": "latest_wins",
     "sources": [{"method": SOURCE_METHOD, "key_field": "item_number", "value_field": field}]}
    for name, field in FIELDS.items()
]


def declare_item_pack(connection) -> int:
    """Declare the item pack lookup where items are named and none exists yet; how many were made.

    (logspace with "item description", no "item pack") -> 1 ; (run again) -> 0 ; (no names) -> 0
    """
    result = connection.execute(sa.text("""
        INSERT INTO analytics_lookups (id, customer_code, name, description, key_field, attributes,
                                       enabled, created_by, created_at, updated_at)
        SELECT gen_random_uuid(), d.customer_code, CAST(:name AS varchar),
               CAST(:description AS text), 'item_number', CAST(:attributes AS jsonb),
               true, CAST(:by AS varchar), now(), now()
          FROM analytics_lookups d
         WHERE d.name = 'item description'
           AND NOT EXISTS (SELECT 1 FROM analytics_lookups p
                            WHERE p.customer_code = d.customer_code AND p.name = CAST(:name AS varchar))
    """), {"name": NAME, "attributes": json.dumps(ATTRIBUTES), "by": DECLARED_BY,
           "description": "What one case of an item holds, from the pick-line details call"})
    return result.rowcount or 0


def upgrade() -> None:
    declare_item_pack(op.get_bind())


def downgrade() -> None:
    connection = op.get_bind()
    connection.execute(sa.text("""
        DELETE FROM analytics_lookup_values v
         USING analytics_lookups l
         WHERE l.name = :name AND l.created_by = :by
           AND v.customer_code = l.customer_code AND v.lookup = l.name
    """), {"name": NAME, "by": DECLARED_BY})
    connection.execute(sa.text("DELETE FROM analytics_lookups WHERE name = :name AND created_by = :by"),
                       {"name": NAME, "by": DECLARED_BY})
