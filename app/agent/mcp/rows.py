"""The MCP ports over plain dict rows, so the Postgres rows import nothing from this package.

`save_server` is the one way to approve a server: it refuses an inconsistent set of pins
before any row is written.

`RowMcpCatalog` and `RowApprovalStore` turn the rows of `McpRows` (in Postgres:
`app/services/mcp/rows.py`) into the records this package uses, and back. A pin whose stored
version is not the fingerprint of its stored text is dropped: a row edited by hand is never
taken for the reviewed tool.
"""

from __future__ import annotations

import logging
from dataclasses import asdict
from datetime import datetime
from typing import Any, Mapping, Protocol

from app.agent.mcp.approvals import Approval
from app.agent.mcp.pins import PinnedTool, ServerApproval, tool_version

logger = logging.getLogger(__name__)


class McpRows(Protocol):
    """Approved servers, pins and approvals as plain dict rows."""

    async def approved_servers(self, customer_code: str) -> list[dict]: ...

    async def approved_server(self, customer_code: str, server: str) -> dict | None: ...

    async def create(self, approval: Mapping) -> bool: ...

    async def get(self, customer_code: str, approval_id: str) -> dict | None: ...

    async def try_claim(self, customer_code: str, approval_id: str, *, claimed_by: str,
                        idempotency_key: str, now: datetime, revision: str,
                        approver: str) -> bool: ...

    async def try_reclaim(self, customer_code: str, approval_id: str, *, claimed_by: str,
                          now: datetime, stale_before: datetime) -> bool: ...

    async def renew_claim(self, customer_code: str, approval_id: str, *, claimed_by: str,
                          now: datetime) -> bool: ...

    async def finish(self, customer_code: str, approval_id: str, *, claimed_by: str,
                     status: str, outcome: Mapping, now: datetime,
                     next_check_at: datetime | None) -> bool: ...

    async def due(self, customer_code: str, *, now: datetime,
                  stale_before: datetime) -> list[str]: ...

    async def replace_pending(self, approval: Mapping, *, was_revision: str) -> bool: ...

    async def postpone(self, customer_code: str, approval_id: str, *, now: datetime,
                       stale_before: datetime, retry_at: datetime,
                       max_failures: int) -> bool: ...

    async def refuse(self, customer_code: str, approval_id: str, *, status: str,
                     outcome: Mapping, now: datetime, revision: str) -> bool: ...

    async def release_failed(self, customer_code: str, approval_id: str, *, claimed_by: str,
                             now: datetime, retry_at: datetime,
                             max_failures: int) -> bool: ...


async def save_server(rows: Any, approval: ServerApproval, *, secret_id: Any,
                      approved_by: str, now: datetime) -> None:
    """Store an approved server with exactly its pins; ValueError when they are inconsistent.

    (tasks with create_task looking up with find_task, a pinned read) -> stored ;
    (a lookup that is a write) -> ValueError, nothing stored
    """
    problems = approval.problems()
    if problems:
        raise ValueError("; ".join(problems))
    await rows.approve_server(customer_code=approval.tenant, server=approval.server,
                              url=approval.url, account=approval.account, secret_id=secret_id,
                              pins=[pin_row(pin) for pin in approval.tools],
                              approved_by=approved_by, now=now)


class RowMcpCatalog:
    """`McpCatalog` over `McpRows`, read fresh at every check."""

    def __init__(self, rows: McpRows) -> None:
        self._rows = rows

    async def approved_servers(self, tenant: str) -> tuple[ServerApproval, ...]:
        return tuple(_server(row) for row in await self._rows.approved_servers(tenant))

    async def approved_server(self, tenant: str, server: str) -> ServerApproval | None:
        row = await self._rows.approved_server(tenant, server)
        return None if row is None else _server(row)


class RowApprovalStore:
    """`ApprovalStore` over `McpRows`; every change is the rows' own conditional update."""

    def __init__(self, rows: McpRows) -> None:
        self._rows = rows

    async def create(self, approval: Approval) -> bool:
        return await self._rows.create(approval_row(approval))

    async def get(self, tenant: str, approval_id: str) -> Approval | None:
        row = await self._rows.get(tenant, approval_id)
        return None if row is None else _approval(row)

    async def try_claim(self, tenant: str, approval_id: str, *, claimed_by: str,
                        idempotency_key: str, now: datetime, revision: str,
                        approver: str) -> bool:
        return await self._rows.try_claim(tenant, approval_id, claimed_by=claimed_by,
                                          idempotency_key=idempotency_key, now=now,
                                          revision=revision, approver=approver)

    async def try_reclaim(self, tenant: str, approval_id: str, *, claimed_by: str,
                          now: datetime, stale_before: datetime) -> bool:
        return await self._rows.try_reclaim(tenant, approval_id, claimed_by=claimed_by,
                                            now=now, stale_before=stale_before)

    async def renew_claim(self, tenant: str, approval_id: str, *, claimed_by: str,
                          now: datetime) -> bool:
        return await self._rows.renew_claim(tenant, approval_id, claimed_by=claimed_by, now=now)

    async def finish(self, tenant: str, approval_id: str, *, claimed_by: str, status: str,
                     outcome: Mapping[str, Any], now: datetime,
                     next_check_at: datetime | None = None) -> bool:
        return await self._rows.finish(tenant, approval_id, claimed_by=claimed_by,
                                       status=status, outcome=outcome, now=now,
                                       next_check_at=next_check_at)

    async def due(self, tenant: str, *, now: datetime, stale_before: datetime) -> list[str]:
        return await self._rows.due(tenant, now=now, stale_before=stale_before)

    async def replace_pending(self, approval: Approval, *, was_revision: str) -> bool:
        return await self._rows.replace_pending(approval_row(approval),
                                                was_revision=was_revision)

    async def postpone(self, tenant: str, approval_id: str, *, now: datetime,
                       stale_before: datetime, retry_at: datetime, max_failures: int) -> bool:
        return await self._rows.postpone(tenant, approval_id, now=now,
                                         stale_before=stale_before, retry_at=retry_at,
                                         max_failures=max_failures)

    async def refuse(self, tenant: str, approval_id: str, *, status: str,
                     outcome: Mapping[str, Any], now: datetime, revision: str) -> bool:
        return await self._rows.refuse(tenant, approval_id, status=status, outcome=outcome,
                                       now=now, revision=revision)

    async def release_failed(self, tenant: str, approval_id: str, *, claimed_by: str,
                             now: datetime, retry_at: datetime, max_failures: int) -> bool:
        return await self._rows.release_failed(tenant, approval_id, claimed_by=claimed_by,
                                               now=now, retry_at=retry_at,
                                               max_failures=max_failures)


def pin_row(pin: PinnedTool) -> dict:
    """A pin as the row `approve_server` stores, its version computed here."""
    return {"tool_name": pin.name, "description": pin.description,
            "input_schema": dict(pin.input_schema), "effect": pin.effect,
            "idempotency_argument": pin.idempotency_argument,
            "is_deduplicating": pin.is_deduplicating, "lookup_tool": pin.lookup_tool,
            "site_argument": pin.site_argument, "company_argument": pin.company_argument,
            "result_site_field": pin.result_site_field,
            "result_company_field": pin.result_company_field,
            "is_company_neutral": pin.is_company_neutral,
            "result_fields": list(pin.result_fields), "version": pin.version}


def approval_row(approval: Approval) -> dict:
    """An approval as a row: the record's fields, the tenant named customer_code."""
    row = asdict(approval)
    row["customer_code"] = row.pop("tenant")
    row["arguments"] = dict(approval.arguments)
    row["outcome"] = None if approval.outcome is None else dict(approval.outcome)
    row["recovery_policy"] = dict(approval.recovery_policy)
    row["run_scope"] = dict(approval.run_scope)
    return row


def _approval(row: Mapping) -> Approval:
    values = dict(row)
    values["tenant"] = values.pop("customer_code")
    return Approval(**values)


def _server(row: Mapping) -> ServerApproval:
    """The approval of a server row, without any pin whose text no longer has its version."""
    pins = []
    for pin_row_ in row["tools"]:
        pin = PinnedTool(name=pin_row_["tool_name"], description=pin_row_["description"],
                         input_schema=pin_row_["input_schema"], effect=pin_row_["effect"],
                         idempotency_argument=pin_row_["idempotency_argument"],
                         is_deduplicating=bool(pin_row_["is_deduplicating"]),
                         lookup_tool=pin_row_["lookup_tool"],
                         site_argument=pin_row_["site_argument"],
                         company_argument=pin_row_["company_argument"],
                         result_site_field=pin_row_["result_site_field"],
                         result_company_field=pin_row_["result_company_field"],
                         is_company_neutral=bool(pin_row_["is_company_neutral"]),
                         result_fields=tuple(pin_row_["result_fields"] or ()))
        if tool_version(pin.name, pin.description, pin.input_schema) != pin_row_["version"]:
            logger.warning("mcp.pin_mismatch tenant=%s server=%s tool=%s",
                           row["customer_code"], row["server"], pin.name)
            continue
        pins.append(pin)
    # a row set that is not consistent (a lookup that is not a pinned read, a site argument
    # the schema lacks) loses the pins it names, so it is never offered or run
    return ServerApproval(tenant=row["customer_code"], server=row["server"], url=row["url"],
                          secret_ref=row["secret_id"], tools=tuple(pins),
                          account=row["account"]).without_invalid_pins()
