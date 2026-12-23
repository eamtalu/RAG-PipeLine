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

from sqlalchemy import and_, case, delete, func, or_, select, update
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
    "created_at", "expires_at", "finished_at", "next_check_at", "run_scope",
    "check_failures", "revision")
_PIN_FIELDS = ("tool_name", "description", "input_schema", "effect", "idempotency_argument",
               "is_deduplicating", "lookup_tool", "site_argument", "company_argument",
               "result_site_field", "result_company_field", "is_company_neutral",
               "result_fields", "version")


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
        -> the same server row, one pin row ; two first approvals at once -> one row, the
        second waits for the first and replaces its pins
        """
        if len(pins) > MAX_PINS_PER_SERVER:
            raise ValueError(f"a server may have at most {MAX_PINS_PER_SERVER} pinned tools")
        values = dict(customer_code=customer_code, server=server, url=url, account=account,
                      secret_id=secret_id, status=APPROVED, approved_by=approved_by,
                      approved_at=now, revoked_at=None)
        statement = pg_insert(McpServer).values(id=uuid.uuid4(), **values)
        async with self._session_factory() as db:
            # Step 1: Upsert the server row in one statement, which also locks it until the
            # commit, so two approvals at once never race on the unique key or on the pins.
            await db.execute(statement.on_conflict_do_update(
                index_elements=[McpServer.customer_code, McpServer.server],
                set_={k: statement.excluded[k] for k in values
                      if k not in ("customer_code", "server")}))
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
        return await self._servers_with_pins(customer_code, None)

    async def approved_server(self, customer_code: str, server: str) -> dict | None:
        """One approved server of the tenant with its pins; None when revoked or unknown."""
        found = await self._servers_with_pins(customer_code, server)
        return found[0] if found else None

    async def _servers_with_pins(self, customer_code: str, server: str | None) -> list[dict]:
        """Approved servers joined with their pins in ONE statement, so a server row and its
        pins always come from the same committed approval, never a mix of two."""
        conditions = [McpServer.customer_code == customer_code, McpServer.status == APPROVED]
        if server is not None:
            conditions.append(McpServer.server == server)
        statement = (
            select(McpServer, McpPinnedTool)
            .outerjoin(McpPinnedTool, and_(McpPinnedTool.customer_code == McpServer.customer_code,
                                           McpPinnedTool.server == McpServer.server))
            .where(*conditions)
            .order_by(McpServer.server, McpPinnedTool.tool_name)
            .limit(MAX_SERVERS_PER_TENANT * (MAX_PINS_PER_SERVER + 1)))
        async with self._session_factory() as db:
            pairs = (await db.execute(statement)).all()
        servers: dict[str, McpServer] = {}
        pins: dict[str, list[McpPinnedTool]] = {}
        for row, pin in pairs:
            servers.setdefault(row.server, row)
            pins.setdefault(row.server, [])
            if pin is not None:
                pins[row.server].append(pin)
        return [_server_row(servers[name], pins[name])
                for name in sorted(servers)[:MAX_SERVERS_PER_TENANT]]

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
                        idempotency_key: str, now: datetime, revision: str,
                        approver: str) -> bool:
        """Pending, unexpired, exactly this revision and approver -> claimed with the key, in
        one UPDATE; False when lost or replaced."""
        return await self._update(
            (McpActionApproval.customer_code == customer_code,
             McpActionApproval.approval_id == approval_id,
             McpActionApproval.status == PENDING, McpActionApproval.expires_at > now,
             McpActionApproval.revision == revision,
             McpActionApproval.approver == approver),
            status=CLAIMED, claimed_by=claimed_by, claimed_at=now,
            idempotency_key=idempotency_key)

    async def try_reclaim(self, customer_code: str, approval_id: str, *, claimed_by: str,
                          now: datetime, stale_before: datetime) -> bool:
        """A stale claim, or an unknown outcome whose next check is due (or not set) ->
        claimed by this token, in one UPDATE, so a second sweep cannot skip the retry delay."""
        return await self._update(
            (McpActionApproval.customer_code == customer_code,
             McpActionApproval.approval_id == approval_id,
             or_(and_(McpActionApproval.status == CLAIMED,
                      McpActionApproval.claimed_at < stale_before),
                 and_(McpActionApproval.status == UNKNOWN,
                      McpActionApproval.next_check_at <= now))),
            status=CLAIMED, claimed_by=claimed_by, claimed_at=now)

    async def replace_pending(self, approval: Mapping, *, was_revision: str) -> bool:
        """Replace a pending approval of the same operation with its newer proposal, in one
        conditional UPDATE; False once it is claimed, ended or already changed."""
        values = {k: approval[k] for k in _APPROVAL_FIELDS
                  if k not in ("approval_id", "customer_code")}
        return await self._update(
            (McpActionApproval.customer_code == approval["customer_code"],
             McpActionApproval.approval_id == approval["approval_id"],
             McpActionApproval.status == PENDING,
             McpActionApproval.revision == was_revision),
            **values)

    async def postpone(self, customer_code: str, approval_id: str, *, now: datetime,
                       stale_before: datetime, retry_at: datetime, max_failures: int) -> bool:
        """Count a sweep's failure on a due write, in one conditional UPDATE: unknown, due
        again at `retry_at`, or left for a person after `max_failures`."""
        failures = McpActionApproval.check_failures + 1
        return await self._update(
            (McpActionApproval.customer_code == customer_code,
             McpActionApproval.approval_id == approval_id, _due(now, stale_before)),
            status=UNKNOWN, claimed_by=None, check_failures=failures,
            next_check_at=case((failures < max_failures, retry_at), else_=None))

    async def renew_claim(self, customer_code: str, approval_id: str, *, claimed_by: str,
                          now: datetime) -> bool:
        """Move this token's unexpired claim on; False when it no longer holds it or the
        approval expired."""
        return await self._update(
            (McpActionApproval.customer_code == customer_code,
             McpActionApproval.approval_id == approval_id,
             McpActionApproval.status == CLAIMED, McpActionApproval.claimed_by == claimed_by,
             McpActionApproval.expires_at > now),
            claimed_at=now)

    async def finish(self, customer_code: str, approval_id: str, *, claimed_by: str,
                     status: str, outcome: Mapping, now: datetime,
                     next_check_at: datetime | None = None) -> bool:
        """Record the ending only while this token holds the claim."""
        return await self._update(
            (McpActionApproval.customer_code == customer_code,
             McpActionApproval.approval_id == approval_id,
             McpActionApproval.status == CLAIMED, McpActionApproval.claimed_by == claimed_by),
            status=status, outcome=dict(outcome), finished_at=now, next_check_at=next_check_at)

    async def refuse(self, customer_code: str, approval_id: str, *, status: str,
                     outcome: Mapping, now: datetime, revision: str) -> bool:
        """End a pending approval of exactly this revision without a call."""
        return await self._update(
            (McpActionApproval.customer_code == customer_code,
             McpActionApproval.approval_id == approval_id,
             McpActionApproval.status == PENDING,
             McpActionApproval.revision == revision),
            status=status, outcome=dict(outcome), finished_at=now)

    async def release_failed(self, customer_code: str, approval_id: str, *, claimed_by: str,
                             now: datetime, retry_at: datetime, max_failures: int) -> bool:
        """The claim's owner gives up after an error, in one UPDATE: unknown, the failure
        counted, due again or left for a person."""
        failures = McpActionApproval.check_failures + 1
        return await self._update(
            (McpActionApproval.customer_code == customer_code,
             McpActionApproval.approval_id == approval_id,
             McpActionApproval.status == CLAIMED, McpActionApproval.claimed_by == claimed_by),
            status=UNKNOWN, claimed_by=None, check_failures=failures,
            next_check_at=case((failures < max_failures, retry_at), else_=None))

    async def due(self, customer_code: str, *, now: datetime,
                  stale_before: datetime) -> list[str]:
        """The tenant's writes a sweep should settle now, one batch, the longest waiting first:
        claims older than the lease, and unknown writes whose next check is due. An unknown
        write only a person can settle has no next check, so it never fills the batch.

        ("acme", 07:00, 06:50) -> ["ap-3", "ap-9"] ; nothing due -> []
        """
        waiting_since = func.coalesce(McpActionApproval.next_check_at,
                                      McpActionApproval.claimed_at)
        async with self._session_factory() as db:
            ids = (await db.execute(
                select(McpActionApproval.approval_id)
                .where(McpActionApproval.customer_code == customer_code,
                       _due(now, stale_before))
                .order_by(waiting_since).limit(SWEEP_BATCH))).scalars().all()
        return list(ids)

    async def tenants_with_due(self, *, now: datetime, stale_before: datetime) -> list[str]:
        """The tenants that have a write a sweep should settle now, at most one batch of them.

        (07:00, a stale claim of acme) -> ["acme"] ; nothing due -> []
        """
        async with self._session_factory() as db:
            codes = (await db.execute(
                select(McpActionApproval.customer_code).where(_due(now, stale_before))
                .group_by(McpActionApproval.customer_code)
                .order_by(McpActionApproval.customer_code).limit(SWEEP_BATCH))).scalars().all()
        return list(codes)

    async def _update(self, conditions: tuple, **values) -> bool:
        """One conditional UPDATE in its own short transaction; True when it changed the row."""
        async with self._session_factory() as db:
            result = await db.execute(update(McpActionApproval).where(*conditions)
                                      .values(**values))
            await db.commit()
        return result.rowcount == 1


def _due(now: datetime, stale_before: datetime):
    """The condition that a sweep should look at a write now: a stale claim, or a scheduled
    unknown whose check has come."""
    return or_(and_(McpActionApproval.status == CLAIMED,
                    McpActionApproval.claimed_at < stale_before),
               and_(McpActionApproval.status == UNKNOWN,
                    McpActionApproval.next_check_at <= now))


def _server_row(server: McpServer, pins) -> dict:
    return {"customer_code": server.customer_code, "server": server.server, "url": server.url,
            "account": server.account,
            "secret_id": None if server.secret_id is None else str(server.secret_id),
            "tools": [{k: getattr(p, k) for k in _PIN_FIELDS} for p in pins]}
