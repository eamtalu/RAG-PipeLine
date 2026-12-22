"""The Postgres MCP rows: approved servers, their pinned tools, and approvals of writes.

The agent's MCP code hands over and gets back plain dict rows (`app/agent/mcp/rows.py` turns
them into its records), so this module imports nothing from the agent package. Every query
names the tenant. Each call is one short session, and every state change of an approval is one
conditional UPDATE, so two presses or two processes can never both win.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Callable, Mapping

from sqlalchemy import and_, delete, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.persistence.models.mcp import McpActionApproval, McpPinnedTool, McpServer

APPROVED, REVOKED = "approved", "revoked"
PENDING, CLAIMED, UNKNOWN = "pending", "claimed", "unknown"
#: the most pins one server may have; more is refused loudly rather than cut short
MAX_PINS_PER_SERVER = 100
#: the most servers one tenant may approve
MAX_SERVERS_PER_TENANT = 20
#: approvals one sweep returns
SWEEP_BATCH = 100

_APPROVAL_FIELDS = (
    "approval_id", "customer_code", "server", "destination", "tool", "tool_version",
    "recovery_policy", "arguments", "payload_hash", "approver", "proposed_by", "step",
    "summary", "status", "idempotency_key", "claimed_by", "claimed_at", "outcome",
    "created_at", "expires_at", "finished_at")
_PIN_FIELDS = ("tool_name", "description", "input_schema", "effect", "idempotency_argument",
               "is_deduplicating", "lookup_tool", "version")


class PostgresMcpRows:
    """Approved MCP servers, pins and write approvals in Postgres, one short session per call."""

    def __init__(self, session_factory: Callable[[], AsyncSession]):
        self._session_factory = session_factory

    # ---- servers and pins --------------------------------------------------------------

    async def approve_server(self, *, customer_code: str, server: str, url: str,
                             account: str, secret_id: uuid.UUID | None, pins: list[Mapping],
                             approved_by: str, now: datetime) -> None:
        """Approve a server for the tenant with exactly these pins, replacing any earlier ones.

        ("acme", "tasks", 2 pins) -> one server row, two pin rows ; approved again with 1 pin
        -> the same server row, one pin row
        """
        if len(pins) > MAX_PINS_PER_SERVER:
            raise ValueError(f"a server may have at most {MAX_PINS_PER_SERVER} pinned tools")
        async with self._session_factory() as db:
            # Step 1: Upsert the server row, so a re-approval keeps one row and clears a revoke.
            row = (await db.execute(select(McpServer).where(
                McpServer.customer_code == customer_code, McpServer.server == server)
            )).scalar_one_or_none()
            if row is None:
                db.add(McpServer(customer_code=customer_code, server=server, url=url,
                                 account=account, secret_id=secret_id, status=APPROVED,
                                 approved_by=approved_by, approved_at=now))
                await db.flush()
            else:
                row.url, row.account, row.secret_id = url, account, secret_id
                row.status = APPROVED
                row.approved_by, row.approved_at, row.revoked_at = approved_by, now, None
            # Step 2: Replace the pins in the same transaction, so a reader never sees the new
            # server with the old pins.
            await db.execute(delete(McpPinnedTool).where(
                McpPinnedTool.customer_code == customer_code, McpPinnedTool.server == server))
            for pin in pins:
                db.add(McpPinnedTool(customer_code=customer_code, server=server,
                                     approved_by=approved_by, approved_at=now,
                                     **{k: pin[k] for k in _PIN_FIELDS}))
            await db.commit()

    async def revoke_server(self, customer_code: str, server: str, *, now: datetime) -> bool:
        """Revoke a server for the tenant; its rows stay for the approvals' history."""
        async with self._session_factory() as db:
            result = await db.execute(
                update(McpServer)
                .where(McpServer.customer_code == customer_code, McpServer.server == server,
                       McpServer.status == APPROVED)
                .values(status=REVOKED, revoked_at=now))
            await db.commit()
        return result.rowcount == 1

    async def approved_servers(self, customer_code: str) -> list[dict]:
        """The tenant's approved servers, each with its pins. ("acme") -> [{"server": ...}]"""
        async with self._session_factory() as db:
            servers = (await db.execute(
                select(McpServer)
                .where(McpServer.customer_code == customer_code, McpServer.status == APPROVED)
                .order_by(McpServer.server).limit(MAX_SERVERS_PER_TENANT))).scalars().all()
            pins = (await db.execute(
                select(McpPinnedTool)
                .where(McpPinnedTool.customer_code == customer_code,
                       McpPinnedTool.server.in_([s.server for s in servers]))
                .order_by(McpPinnedTool.server, McpPinnedTool.tool_name)
                .limit(MAX_SERVERS_PER_TENANT * MAX_PINS_PER_SERVER))).scalars().all()
        return [_server_row(s, [p for p in pins if p.server == s.server]) for s in servers]

    async def approved_server(self, customer_code: str, server: str) -> dict | None:
        """One approved server of the tenant with its pins; None when revoked or unknown."""
        async with self._session_factory() as db:
            row = (await db.execute(
                select(McpServer).where(McpServer.customer_code == customer_code,
                                        McpServer.server == server,
                                        McpServer.status == APPROVED))).scalar_one_or_none()
            if row is None:
                return None
            pins = (await db.execute(
                select(McpPinnedTool)
                .where(McpPinnedTool.customer_code == customer_code,
                       McpPinnedTool.server == server)
                .order_by(McpPinnedTool.tool_name)
                .limit(MAX_PINS_PER_SERVER))).scalars().all()
        return _server_row(row, pins)

    # ---- approvals ---------------------------------------------------------------------

    async def create(self, approval: Mapping) -> bool:
        """Insert the approval once. (ap-1) -> True ; ap-1 again -> False, the row unchanged"""
        statement = (pg_insert(McpActionApproval)
                     .values(id=uuid.uuid4(), **{k: approval[k] for k in _APPROVAL_FIELDS})
                     .on_conflict_do_nothing(index_elements=[McpActionApproval.customer_code,
                                                             McpActionApproval.approval_id]))
        async with self._session_factory() as db:
            result = await db.execute(statement)
            await db.commit()
        return result.rowcount == 1

    async def get(self, customer_code: str, approval_id: str) -> dict | None:
        async with self._session_factory() as db:
            row = (await db.execute(select(McpActionApproval).where(
                McpActionApproval.customer_code == customer_code,
                McpActionApproval.approval_id == approval_id))).scalar_one_or_none()
        return None if row is None else {k: getattr(row, k) for k in _APPROVAL_FIELDS}

    async def try_claim(self, customer_code: str, approval_id: str, *, claimed_by: str,
                        idempotency_key: str, now: datetime) -> bool:
        """Pending and unexpired -> claimed with the key, in one UPDATE; False when lost."""
        return await self._update(
            (McpActionApproval.customer_code == customer_code,
             McpActionApproval.approval_id == approval_id,
             McpActionApproval.status == PENDING, McpActionApproval.expires_at > now),
            status=CLAIMED, claimed_by=claimed_by, claimed_at=now,
            idempotency_key=idempotency_key)

    async def try_reclaim(self, customer_code: str, approval_id: str, *, claimed_by: str,
                          now: datetime, stale_before: datetime) -> bool:
        """A stale claim or an unknown outcome -> claimed by this token, in one UPDATE."""
        return await self._update(
            (McpActionApproval.customer_code == customer_code,
             McpActionApproval.approval_id == approval_id,
             or_(and_(McpActionApproval.status == CLAIMED,
                      McpActionApproval.claimed_at < stale_before),
                 McpActionApproval.status == UNKNOWN)),
            status=CLAIMED, claimed_by=claimed_by, claimed_at=now)

    async def renew_claim(self, customer_code: str, approval_id: str, *, claimed_by: str,
                          now: datetime) -> bool:
        """Move this token's claim on; False when it no longer holds it."""
        return await self._update(
            (McpActionApproval.customer_code == customer_code,
             McpActionApproval.approval_id == approval_id,
             McpActionApproval.status == CLAIMED, McpActionApproval.claimed_by == claimed_by),
            claimed_at=now)

    async def finish(self, customer_code: str, approval_id: str, *, claimed_by: str,
                     status: str, outcome: Mapping, now: datetime) -> bool:
        """Record the ending only while this token holds the claim."""
        return await self._update(
            (McpActionApproval.customer_code == customer_code,
             McpActionApproval.approval_id == approval_id,
             McpActionApproval.status == CLAIMED, McpActionApproval.claimed_by == claimed_by),
            status=status, outcome=dict(outcome), finished_at=now)

    async def refuse(self, customer_code: str, approval_id: str, *, status: str,
                     outcome: Mapping, now: datetime) -> bool:
        """End a pending approval without a call."""
        return await self._update(
            (McpActionApproval.customer_code == customer_code,
             McpActionApproval.approval_id == approval_id,
             McpActionApproval.status == PENDING),
            status=status, outcome=dict(outcome), finished_at=now)

    async def unsettled(self, customer_code: str, *, stale_before: datetime) -> list[str]:
        """The tenant's writes a reconcile sweep should look at: claims older than the lease,
        and unknown outcomes, oldest claim first, one batch.

        ("acme", 06:50) -> ["ap-3", "ap-9"] ; nothing unclear -> []
        """
        async with self._session_factory() as db:
            ids = (await db.execute(
                select(McpActionApproval.approval_id)
                .where(McpActionApproval.customer_code == customer_code,
                       or_(and_(McpActionApproval.status == CLAIMED,
                                McpActionApproval.claimed_at < stale_before),
                           McpActionApproval.status == UNKNOWN))
                .order_by(McpActionApproval.claimed_at).limit(SWEEP_BATCH))).scalars().all()
        return list(ids)

    async def _update(self, conditions: tuple, **values) -> bool:
        """One conditional UPDATE in its own short transaction; True when it changed the row."""
        async with self._session_factory() as db:
            result = await db.execute(update(McpActionApproval).where(*conditions)
                                      .values(**values))
            await db.commit()
        return result.rowcount == 1


def _server_row(server: McpServer, pins) -> dict:
    return {"customer_code": server.customer_code, "server": server.server, "url": server.url,
            "account": server.account,
            "secret_id": None if server.secret_id is None else str(server.secret_id),
            "tools": [{k: getattr(p, k) for k in _PIN_FIELDS} for p in pins]}
