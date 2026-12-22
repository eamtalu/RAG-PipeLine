# mcp.py - approved MCP servers, their pinned tools, and approvals of proposed writes (Gate 2
#   step K, chunk 417)
#
#   mcp_servers: one row per tenant and server: the Streamable HTTP address, the account
#   writes land in, the tenant secret
#   that holds its token (a soft reference to tenant_secrets.id, revealed only for the same
#   tenant), and whether it is approved or revoked. A revoked server keeps its row, so the
#   history of its approvals still names it, but none of its tools is offered or run.
#
#   mcp_pinned_tools: the tools approved on a server, each pinned to the exact name,
#   description and input schema that were reviewed. version is the sha256 fingerprint of
#   those three (app/agent/mcp/pins.py): a server that changes a tool no longer matches its
#   pin, and the tool is refused until it is pinned again. effect (read | write) is decided by
#   the person who pins it, never taken from the server. The foreign key is (customer_code,
#   server), so a pin can only belong to a server of its own tenant.
#
#   mcp_action_approvals: one row per proposed write, stored before its Approve card is sent.
#   It is bound, by payload_hash, to the server's destination (address and account), the
#   tool's pinned version and recovery policy, and the exact arguments, and to the one approver
#   and an expiry. approval_id comes from the proposing run, step and that hash, so a resumed
#   workflow proposing the same action again finds the same row. The executor claims it in one
#   conditional UPDATE that also sets the idempotency key (the stored intent), renews the claim
#   right before the call, then calls once and records the outcome:
#   pending -> claimed -> done | failed | unknown ; pending -> refused | expired.
#   server is a soft reference: an approval outlives a revoked server.

import uuid
from datetime import datetime

from sqlalchemy import (
    Boolean, DateTime, ForeignKeyConstraint, Index, Integer, String, UniqueConstraint)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.config.database import Base


class McpServer(Base):
    __tablename__ = "mcp_servers"
    __table_args__ = (
        # the target of the pins' tenant-scoped foreign key, and "this tenant's server"
        UniqueConstraint("customer_code", "server", name="uq_mcp_servers_customer_server"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    customer_code: Mapped[str] = mapped_column(String(64), nullable=False)
    # the name in the namespace mcp.<server>
    server: Mapped[str] = mapped_column(String(24), nullable=False)
    url: Mapped[str] = mapped_column(String(500), nullable=False)
    # the account or project on the server that writes land in, as the approver named it;
    # part of every approval's destination, so a token for another account needs a new one
    account: Mapped[str] = mapped_column(String(200), nullable=False)
    # tenant_secrets.id of the token, revealed for this tenant only; NULL = no token
    secret_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    # approved | revoked
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    approved_by: Mapped[str] = mapped_column(String(128), nullable=False)
    approved_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class McpPinnedTool(Base):
    __tablename__ = "mcp_pinned_tools"
    __table_args__ = (
        ForeignKeyConstraint(
            ["customer_code", "server"], ["mcp_servers.customer_code", "mcp_servers.server"],
            name="fk_mcp_pinned_tools_server", ondelete="CASCADE"),
        # also serves "this tenant's pins of a server", so no separate index
        UniqueConstraint("customer_code", "server", "tool_name",
                         name="uq_mcp_pinned_tools_customer_server_tool"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    customer_code: Mapped[str] = mapped_column(String(64), nullable=False)
    server: Mapped[str] = mapped_column(String(24), nullable=False)
    tool_name: Mapped[str] = mapped_column(String(36), nullable=False)
    description: Mapped[str] = mapped_column(String(2000), nullable=False)
    input_schema: Mapped[dict] = mapped_column(JSONB, nullable=False)
    # read | write
    effect: Mapped[str] = mapped_column(String(8), nullable=False)
    # the argument each write's idempotency key is sent in; NULL = no key is sent
    idempotency_argument: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # the person who pinned it confirmed the destination keeps one write per key
    is_deduplicating: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # a pinned read tool of the same server that tells from the key whether the write exists
    lookup_tool: Mapped[str | None] = mapped_column(String(36), nullable=True)
    # the argument that names the site a call is about; NULL = the tool is not about one site,
    # so only a person who sees every site may use it
    site_argument: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # the argument that names the company a call is about; a run of one company may use only
    # a tool that names it
    company_argument: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # for a read about one site or company: the field of each returned record holding it
    result_site_field: Mapped[str | None] = mapped_column(String(64), nullable=True)
    result_company_field: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # for a read about one site or company: the only record fields passed on, plain values
    result_fields: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    # the pinner confirmed the tool handles no company's data (a task desk)
    is_company_neutral: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # sha256 of name, description and input schema, checked against the row on every read
    version: Mapped[str] = mapped_column(String(64), nullable=False)
    approved_by: Mapped[str] = mapped_column(String(128), nullable=False)
    approved_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class McpActionApproval(Base):
    __tablename__ = "mcp_action_approvals"
    __table_args__ = (
        UniqueConstraint("customer_code", "approval_id",
                         name="uq_mcp_action_approvals_customer_approval"),
        # the reconcile sweep: "this tenant's stale claims, oldest claim first"
        Index("ix_mcp_action_approvals_customer_status_claimed",
              "customer_code", "status", "claimed_at"),
        # the reconcile sweep: "this tenant's unknown writes whose next check is due"
        Index("ix_mcp_action_approvals_customer_status_next_check",
              "customer_code", "status", "next_check_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    approval_id: Mapped[str] = mapped_column(String(64), nullable=False)
    customer_code: Mapped[str] = mapped_column(String(64), nullable=False)
    server: Mapped[str] = mapped_column(String(24), nullable=False)
    # sha256 of the server's address and token reference when proposed
    destination: Mapped[str] = mapped_column(String(64), nullable=False)
    tool: Mapped[str] = mapped_column(String(36), nullable=False)
    tool_version: Mapped[str] = mapped_column(String(64), nullable=False)
    # the pin's policy when proposed, as plain values: key argument, de-duplication, lookup
    # tool and its version, site argument
    recovery_policy: Mapped[dict] = mapped_column(JSONB, nullable=False)
    # what the proposing run was limited to, {"sites": [...], "company": ...}; approval and
    # recovery never go beyond it
    run_scope: Mapped[dict] = mapped_column(JSONB, nullable=False)
    arguments: Mapped[dict] = mapped_column(JSONB, nullable=False)
    payload_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    # the one person who may approve, by Entra object id
    approver: Mapped[str] = mapped_column(String(128), nullable=False)
    # the request or workflow run that proposed it
    proposed_by: Mapped[str] = mapped_column(String(128), nullable=False)
    # the workflow step that proposed it; "" for a person's own question
    step: Mapped[str] = mapped_column(String(64), nullable=False)
    summary: Mapped[str] = mapped_column(String(300), nullable=False)
    # pending | claimed | done | failed | unknown | refused | expired
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    # set by the claim, before the call, and kept for every retry of the write
    idempotency_key: Mapped[str | None] = mapped_column(String(40), nullable=True)
    claimed_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    claimed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # what the destination answered, or why it was refused, as plain values
    outcome: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # when the reconcile sweep should look at an unknown write again; NULL = only a person can
    # settle it, so it never fills the sweep's batch
    next_check_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True),
                                                           nullable=True)
    # how often a sweep failed to look at it; after five it is left for a person
    check_failures: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    # this proposal's own revision, new for every proposal and replacement; the card carries
    # it, and claim and refusal are conditional on it
    revision: Mapped[str] = mapped_column(String(32), nullable=False)
