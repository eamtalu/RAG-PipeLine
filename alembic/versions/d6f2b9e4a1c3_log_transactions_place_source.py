"""where a call's company and warehouse came from, when not from its own request

Revision ID: d6f2b9e4a1c3
Revises: c5e1a8d3f7b2
Create Date: 2026-12-04

Chunk 281 (v2 phase 2, stage 2c). A sign-in names no company and no warehouse in its request;
the WMS's reply does. `log_transactions.place_source` marks a row tagged from that reply
("wms_reply") and one whose reply and next call disagreed ("conflict"). NULL, as on every
existing row, means the request itself carried them. Adding a nullable column is a catalogue
change on the parent and its partitions, with no table rewrite.
"""

import sqlalchemy as sa
from alembic import op

revision = "d6f2b9e4a1c3"
down_revision = "c5e1a8d3f7b2"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("log_transactions", sa.Column("place_source", sa.String(16), nullable=True))


def downgrade() -> None:
    op.drop_column("log_transactions", "place_source")
