"""mcp_servers, mcp_pinned_tools and mcp_action_approvals: approved MCP tools and writes

Revision ID: b3d5f7a9c1e2
Revises: a9b1c3d5e7f0
Create Date: 2026-12-22

Chunk 417 (Gate 2 step K). A tenant approves an MCP server and pins each of its tools to the
reviewed name, description and input schema; a pin's foreign key is (customer_code, server),
so it can only belong to a server of its own tenant. A proposed write is stored as an approval
before its Approve card is sent, and the executor claims it in one conditional update. The
three tables are new and empty, so plain CREATE INDEX takes no lock anyone waits on.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "b3d5f7a9c1e2"
down_revision = "a9b1c3d5e7f0"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "mcp_servers",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("customer_code", sa.String(64), nullable=False),
        sa.Column("server", sa.String(24), nullable=False),
        sa.Column("url", sa.String(500), nullable=False),
        sa.Column("account", sa.String(200), nullable=False),
        sa.Column("secret_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("approved_by", sa.String(128), nullable=False),
        sa.Column("approved_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint("customer_code", "server", name="uq_mcp_servers_customer_server"),
    )
    op.create_table(
        "mcp_pinned_tools",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("customer_code", sa.String(64), nullable=False),
        sa.Column("server", sa.String(24), nullable=False),
        sa.Column("tool_name", sa.String(36), nullable=False),
        sa.Column("description", sa.String(2000), nullable=False),
        sa.Column("input_schema", postgresql.JSONB(), nullable=False),
        sa.Column("effect", sa.String(8), nullable=False),
        sa.Column("idempotency_argument", sa.String(64), nullable=True),
        sa.Column("is_deduplicating", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("lookup_tool", sa.String(36), nullable=True),
        sa.Column("site_argument", sa.String(64), nullable=True),
        sa.Column("company_argument", sa.String(64), nullable=True),
        sa.Column("result_site_field", sa.String(64), nullable=True),
        sa.Column("result_company_field", sa.String(64), nullable=True),
        sa.Column("result_fields", postgresql.JSONB(), nullable=False,
                  server_default=sa.text("'[]'::jsonb")),
        sa.Column("is_company_neutral", sa.Boolean(), nullable=False,
                  server_default=sa.false()),
        sa.Column("version", sa.String(64), nullable=False),
        sa.Column("approved_by", sa.String(128), nullable=False),
        sa.Column("approved_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["customer_code", "server"], ["mcp_servers.customer_code", "mcp_servers.server"],
            name="fk_mcp_pinned_tools_server", ondelete="CASCADE"),
        sa.UniqueConstraint("customer_code", "server", "tool_name",
                            name="uq_mcp_pinned_tools_customer_server_tool"),
    )
    op.create_table(
        "mcp_action_approvals",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("approval_id", sa.String(64), nullable=False),
        sa.Column("customer_code", sa.String(64), nullable=False),
        sa.Column("server", sa.String(24), nullable=False),
        sa.Column("destination", sa.String(64), nullable=False),
        sa.Column("tool", sa.String(36), nullable=False),
        sa.Column("tool_version", sa.String(64), nullable=False),
        sa.Column("recovery_policy", postgresql.JSONB(), nullable=False),
        sa.Column("run_scope", postgresql.JSONB(), nullable=False),
        sa.Column("arguments", postgresql.JSONB(), nullable=False),
        sa.Column("payload_hash", sa.String(64), nullable=False),
        sa.Column("approver", sa.String(128), nullable=False),
        sa.Column("proposed_by", sa.String(128), nullable=False),
        sa.Column("step", sa.String(64), nullable=False),
        sa.Column("summary", sa.String(300), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("idempotency_key", sa.String(40), nullable=True),
        sa.Column("claimed_by", sa.String(64), nullable=True),
        sa.Column("claimed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("outcome", postgresql.JSONB(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("next_check_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("check_failures", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("revision", sa.String(32), nullable=False),
        sa.UniqueConstraint("customer_code", "approval_id",
                            name="uq_mcp_action_approvals_customer_approval"),
    )
    op.create_index(
        "ix_mcp_action_approvals_customer_status_claimed", "mcp_action_approvals",
        ["customer_code", "status", "claimed_at"])
    op.create_index(
        "ix_mcp_action_approvals_customer_status_next_check", "mcp_action_approvals",
        ["customer_code", "status", "next_check_at"])


def downgrade() -> None:
    op.drop_index("ix_mcp_action_approvals_customer_status_next_check",
                  table_name="mcp_action_approvals")
    op.drop_index("ix_mcp_action_approvals_customer_status_claimed",
                  table_name="mcp_action_approvals")
    op.drop_table("mcp_action_approvals")
    op.drop_table("mcp_pinned_tools")
    op.drop_table("mcp_servers")
