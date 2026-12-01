"""job ids up to 128 characters wherever a job id is kept

Revision ID: e4b8d6f0a2c3
Revises: d3a7c5e9f1b2
Create Date: 2026-12-01

Chunk 264. Found live on 1 Dec 2026: the edge names an invite claim job
`claim:<directory id>:<object id>` (79 characters), and agent_runs.request_id (64) refused it, so
no invite claim has completed since step 43. Widening a varchar is a catalogue change in
Postgres: no table rewrite and no index rebuild, only a brief lock.
"""

import sqlalchemy as sa
from alembic import op

revision = "e4b8d6f0a2c3"
down_revision = "d3a7c5e9f1b2"
branch_labels = None
depends_on = None

COLUMNS = (("agent_runs", "request_id", False), ("agent_traces", "request_id", False),
           ("audit_events", "request_id", True), ("teams_conversation_turns", "job_id", True))


def upgrade() -> None:
    for table, column, nullable in COLUMNS:
        op.alter_column(table, column, existing_type=sa.String(64), type_=sa.String(128),
                        existing_nullable=nullable)


def downgrade() -> None:
    for table, column, nullable in COLUMNS:
        op.alter_column(table, column, existing_type=sa.String(128), type_=sa.String(64),
                        existing_nullable=nullable)
