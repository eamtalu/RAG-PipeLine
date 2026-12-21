"""agent_pending_choices: one open clarification card of an Ask conversation

Revision ID: d3e5a7c9b1f4
Revises: c2d4f6a8b0e3
Create Date: 2026-12-21

Chunk 386. When a follow-up fits two earlier subjects equally, the person is shown a card with
one button per subject. The open choice is kept here until a button claims it once, the next
message closes it, or it expires after half an hour. It holds the question's text and no
answer or figure; expired rows are deleted by the retention loop.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "d3e5a7c9b1f4"
down_revision = "c2d4f6a8b0e3"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "agent_pending_choices",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("choice_id", sa.String(32), nullable=False),
        sa.Column("customer_code", sa.String(64), nullable=False),
        sa.Column("conversation_id", sa.String(256), nullable=False),
        sa.Column("partition", sa.String(64), nullable=False, server_default=""),
        sa.Column("sender_object_id", sa.String(128), nullable=False),
        sa.Column("site_id", sa.String(16), nullable=True),
        sa.Column("data_space", sa.String(64), nullable=False),
        sa.Column("company", sa.String(64), nullable=True),
        sa.Column("question", sa.Text, nullable=False),
        sa.Column("subject_ids", postgresql.JSONB, nullable=False),
        sa.Column("decision", postgresql.JSONB, nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("closed_at", sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint("choice_id", name="uq_agent_pending_choices_choice_id"),
    )
    # a new, empty table: the indexes are built at once, there is nothing to lock
    op.create_index("ix_agent_pending_choices_conversation", "agent_pending_choices",
                    ["customer_code", "conversation_id"])
    op.create_index("ix_agent_pending_choices_user", "agent_pending_choices",
                    ["customer_code", "sender_object_id"])


def downgrade() -> None:
    op.drop_index("ix_agent_pending_choices_user", table_name="agent_pending_choices")
    op.drop_index("ix_agent_pending_choices_conversation", table_name="agent_pending_choices")
    op.drop_table("agent_pending_choices")
