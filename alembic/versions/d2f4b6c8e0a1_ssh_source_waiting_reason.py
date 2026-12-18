"""SSH source: why the last poll had nothing to fetch yet.

Revision ID: d2f4b6c8e0a1
Revises: c1e3a5b7d9f0
Create Date: 2026-12-18

A source of a kind that waits for its files (the handheld telemetry log) is not a failing
server when its folder or file is not there yet. `waiting_reason` holds what the last poll
found, so the dialog can show "waiting" instead of an error. Nullable and without a default:
adding it does not rewrite the table.
"""

import sqlalchemy as sa
from alembic import op

revision = "d2f4b6c8e0a1"
down_revision = "c1e3a5b7d9f0"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("log_ssh_sources", sa.Column("waiting_reason", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("log_ssh_sources", "waiting_reason")
