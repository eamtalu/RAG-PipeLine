"""agent_focus_subjects: what one turn of an Ask conversation was about, as fields

Revision ID: c2d4f6a8b0e3
Revises: b1c3e5a7d9f2
Create Date: 2026-12-21

Chunk 381. Conversation history stores the words of each turn; nothing said what a turn was
about in a form code can read. The gateway now saves one row per run that read data inside a
conversation: the selected site, the sites the run could read, the arguments of its data tool
calls and, per argument, whether the person named it or a tool chose it.
No question text, no answer text and no figure is stored here.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "c2d4f6a8b0e3"
down_revision = "b1c3e5a7d9f2"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "agent_focus_subjects",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("request_id", sa.String(128), nullable=False),
        sa.Column("subject_id", sa.String(32), nullable=False),
        sa.Column("customer_code", sa.String(64), nullable=False),
        sa.Column("conversation_id", sa.String(256), nullable=False),
        sa.Column("partition", sa.String(64), nullable=False, server_default=""),
        sa.Column("sender_object_id", sa.String(128), nullable=False),
        sa.Column("site_id", sa.String(16), nullable=True),
        sa.Column("asked_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("fields", postgresql.JSONB, nullable=False),
        sa.Column("sources", postgresql.JSONB, nullable=False),
        sa.Column("provenance", sa.String(32), nullable=False),
        sa.Column("data_space", sa.String(64), nullable=False),
        sa.Column("company", sa.String(64), nullable=True),
        sa.Column("covered_sites", postgresql.JSONB, nullable=False),
        sa.Column("covers_every_site", sa.Boolean, nullable=False, server_default=sa.false()),
        sa.UniqueConstraint("request_id", name="uq_agent_focus_subjects_request_id"),
    )
    # a new, empty table: the indexes are built at once, there is nothing to lock
    op.create_index("ix_agent_focus_subjects_conversation", "agent_focus_subjects",
                    ["customer_code", "conversation_id", "asked_at"])
    op.create_index("ix_agent_focus_subjects_user", "agent_focus_subjects",
                    ["customer_code", "sender_object_id"])


def downgrade() -> None:
    op.drop_index("ix_agent_focus_subjects_user", table_name="agent_focus_subjects")
    op.drop_index("ix_agent_focus_subjects_conversation", table_name="agent_focus_subjects")
    op.drop_table("agent_focus_subjects")
