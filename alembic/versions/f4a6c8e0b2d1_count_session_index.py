"""analytics_facts: index for reading a stock count session by its key (chunk 343).

The stock agent reads the lots of each place's latest count session by the full session key
(customer, warehouse, item, location, count number) with no time limit, so a session counted over
any span is added up whole. Without this index that read scans every count the customer ever took
(444 ms on the dev server, December 2026, and growing). Partial on the count method, so it holds a
few tens of thousands of rows, not every fact.

Plain CREATE INDEX rather than CONCURRENTLY, as in c8d24e6f1a97: `analytics_facts` is a partitioned
parent and PostgreSQL cannot build a partitioned index concurrently; migrations run with the worker
stopped.

Revision ID: f4a6c8e0b2d1
Revises: de460fa145ad
Create Date: 2026-12-15
"""

import sqlalchemy as sa
from alembic import op

revision = "f4a6c8e0b2d1"
down_revision = "de460fa145ad"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_index("ix_analytics_facts_count_session", "analytics_facts",
                    ["customer_code", "warehouse", "item_number", sa.text("(attributes ->> 'Location')"),
                     sa.text("(attributes ->> 'InventoryNumber')")],
                    postgresql_where=sa.text("method = 'ReportCount'"))


def downgrade() -> None:
    op.drop_index("ix_analytics_facts_count_session", table_name="analytics_facts")
