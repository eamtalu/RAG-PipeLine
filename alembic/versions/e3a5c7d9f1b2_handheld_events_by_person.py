"""Handheld events: find one person's events by time.

Revision ID: e3a5c7d9f1b2
Revises: d2f4b6c8e0a1
Create Date: 2026-12-18

The first two searches named for this data are by date and by person. Date has its index
(`ix_handheld_events_customer_device_at`); a person had none, so "the events of one person on
one day" read every event of that day and filtered. This index leads to the person and gives
the rows in time order.

Partial, `user_name IS NOT NULL`: about 6 lines in 100 are written before anyone signed in and
carry no person; a search for a person never wants them.

A plain CREATE INDEX: the table is new and empty wherever this runs first, because telemetry
is switched off until after these migrations.
"""

import sqlalchemy as sa
from alembic import op

revision = "e3a5c7d9f1b2"
down_revision = "d2f4b6c8e0a1"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_index("ix_handheld_events_customer_user", "handheld_events",
                    ["customer_code", "user_name", "device_at"],
                    postgresql_where=sa.text("user_name IS NOT NULL"))


def downgrade() -> None:
    op.drop_index("ix_handheld_events_customer_user", table_name="handheld_events")
