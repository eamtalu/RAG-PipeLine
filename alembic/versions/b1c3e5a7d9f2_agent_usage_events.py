"""agent_usage_events: one usage record per agent run, per person, with no question or answer text

Revision ID: b1c3e5a7d9f2
Revises: a7d9f1b3c5e6
Create Date: 2026-12-21

Chunk 372. usage_daily sums cost per tenant, day, provider and model; nothing said who asked, how
a run ended or what one request cost. The gateway now records one row per run: the request id
(one per message, repeated when an attempt is repeated), the run id, who and where, the task and
tier, the outcome, and the model calls by provider, model and purpose. No text is stored here.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "b1c3e5a7d9f2"
down_revision = "a7d9f1b3c5e6"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "agent_usage_events",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("run_id", sa.String(64), nullable=False),
        sa.Column("request_id", sa.String(128), nullable=False),
        sa.Column("parent_run_id", sa.String(64), nullable=True),
        sa.Column("customer_code", sa.String(64), nullable=False),
        sa.Column("user_id", sa.String(128), nullable=False),
        sa.Column("role_code", sa.String(64), nullable=True),
        sa.Column("site_id", sa.String(64), nullable=True),
        sa.Column("task", sa.String(64), nullable=False),
        sa.Column("agent", sa.String(32), nullable=False),
        sa.Column("tier", sa.String(16), nullable=True),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("latency_ms", sa.Integer(), nullable=False),
        sa.Column("outcome", sa.String(16), nullable=False),
        sa.Column("nudges", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("escalations", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("tool_rounds", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("model_calls", postgresql.JSONB(), nullable=False),
        sa.Column("input_tokens", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("output_tokens", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("cost_usd", sa.Numeric(14, 6), nullable=True),
        sa.UniqueConstraint("run_id", name="uq_agent_usage_events_run_id"),
    )
    op.create_index(
        "ix_agent_usage_events_customer_started",
        "agent_usage_events",
        ["customer_code", "started_at"],
    )
    op.create_index(
        "ix_agent_usage_events_customer_request",
        "agent_usage_events",
        ["customer_code", "request_id"],
    )


def downgrade() -> None:
    op.drop_index("ix_agent_usage_events_customer_request", table_name="agent_usage_events")
    op.drop_index("ix_agent_usage_events_customer_started", table_name="agent_usage_events")
    op.drop_table("agent_usage_events")
