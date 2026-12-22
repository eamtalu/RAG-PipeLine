"""Gate 2 step K (chunk 417): the MCP approvals and pins kept in Postgres.

The same executor as `test_mcp_chunk417.py`, over the Postgres rows and the real SDK test
server: two Approve presses at once write once through the database's conditional update; a
resumed run's second proposal finds the same row; an approval id never reaches another tenant;
a pin edited by hand in its row is not offered; the approver check reads the person's current
access record; and a tenant purge removes every MCP row of the tenant.
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone

import pytest
from sqlalchemy import delete, func, select, update

from app.agent.capabilities.registry import ToolRegistry
from app.agent.mcp.approvals import DONE
from app.agent.mcp.connection import SdkMcpConnector
from app.agent.mcp.executor import ApprovedActionExecutor
from app.agent.mcp.namespace import mcp_namespaces
from app.agent.mcp.pins import ServerApproval, pin_tool
from app.agent.mcp.rows import RowApprovalStore, RowMcpCatalog, pin_row
from app.config.database import async_session
from app.persistence.models.customer import Customer
from app.persistence.models.mcp import McpActionApproval, McpPinnedTool, McpServer
from app.persistence.models.tenant_site import TenantSite
from app.services.access.people import users
from app.services.logspace_cleanup import purge_logspace
from app.services.mcp.host import approver_access
from app.services.mcp.rows import PostgresMcpRows
from tests.agent_helpers import context_for, request_for
from tests.mcp_task_server import RunningTaskServer

CC, OTHER = "mcp417", "mcp417b"
NOW = datetime(2026, 12, 28, 7, 0, tzinfo=timezone.utc)
SUPER = users.Actor.system("superadmin")
SAM = "test-user"  # the person of `request_for`


async def _wipe() -> None:
    async with async_session() as db:
        for cc in (CC, OTHER):
            await purge_logspace(db, cc)


@pytest.fixture
async def tenant():
    await _wipe()
    async with async_session() as db:
        db.add(Customer(customer_code=CC, name=f"{CC} probe"))
        await db.commit()
        db.add(TenantSite(customer_code=CC, site_id="BRI", name="Brighton", sort_order=1))
        await db.commit()
        for object_id, role in ((SAM, "supervisor"), ("u-pick", "picker")):
            await users.create_user(db, CC, object_id, actor=SUPER, now=NOW, send_welcome=False,
                                    change=users.UserChange(display_name="Test Person",
                                                            role_code=role, site_ids=("BRI",)))
        await db.commit()
    yield
    await _wipe()


@pytest.fixture
async def served():
    async with RunningTaskServer() as running:
        yield running


async def _approved(rows: PostgresMcpRows, url: str) -> None:
    """The task server approved for the tenant in Postgres, pinned from its live listing."""
    async with SdkMcpConnector().connect(ServerApproval(CC, "tasks", url)) as connection:
        live = {tool.name: tool for tool in await connection.list_tools()}
    pins = [pin_tool(live["list_tasks"], "read"), pin_tool(live["create_task"], "write")]
    await rows.approve_server(customer_code=CC, server="tasks", url=url,
                              account="warehouse team", secret_id=None,
                              pins=[pin_row(pin) for pin in pins], approved_by="owner",
                              now=NOW)


def _executor(rows: PostgresMcpRows) -> ApprovedActionExecutor:
    return ApprovedActionExecutor(
        store=RowApprovalStore(rows), catalog=RowMcpCatalog(rows),
        connector=SdkMcpConnector(), may_approve=approver_access(async_session),
        clock=lambda: NOW)


async def _proposed(rows: PostgresMcpRows, title: str = "check H-07") -> str:
    """Sam's run proposes a task through the registry; the approval id."""
    catalog = RowMcpCatalog(rows)
    extra = await mcp_namespaces(CC, catalog=catalog, connector=SdkMcpConnector(),
                                 proposer=_executor(rows))
    registry = ToolRegistry().with_namespaces(extra)
    tools = {t.name: t for t in registry.bind(context_for(CC), request_for(CC, "q"),
                                              registry.namespaces()).tools}
    out = json.loads(await tools["mcp_tasks_create_task"].ainvoke({"title": title}))
    return out["approval_id"]


async def test_two_presses_at_once_write_once_through_postgres(tenant, served):
    rows = PostgresMcpRows(async_session)
    await _approved(rows, served.url)
    approval_id = await _proposed(rows)
    seen = (await RowApprovalStore(rows).get(CC, approval_id)).payload_hash
    # two processes, each with its own executor, as two consumers would be
    results = await asyncio.gather(*(
        _executor(rows).approve(CC, approval_id, approver=SAM, seen_payload_hash=seen)
        for _ in range(2)))
    assert sorted(r.status for r in results) == ["already_handled", DONE]
    assert len(served.state.calls) == 1
    stored = await RowApprovalStore(rows).get(CC, approval_id)
    assert stored.status == DONE and stored.idempotency_key and stored.outcome["sent"] is True


async def test_a_second_proposal_of_the_same_action_finds_the_same_row(tenant, served):
    rows = PostgresMcpRows(async_session)
    await _approved(rows, served.url)
    first = await RowApprovalStore(rows).get(CC, await _proposed(rows))
    executor = _executor(rows)
    again = await executor.propose(_action_of(first))
    assert again.approval_id == first.approval_id
    async with async_session() as db:
        count = await db.scalar(select(func.count()).select_from(McpActionApproval)
                                .where(McpActionApproval.customer_code == CC))
    assert count == 1


def _action_of(approval):
    from app.agent.mcp.approvals import ProposedAction
    return ProposedAction(
        tenant=approval.tenant, server=approval.server, destination=approval.destination,
        tool=approval.tool, tool_version=approval.tool_version,
        recovery_policy=approval.recovery_policy, arguments=approval.arguments,
        approver=approval.approver, proposed_by=approval.proposed_by, step=approval.step,
        summary=approval.summary)


async def test_an_approval_id_never_reaches_another_tenant(tenant, served):
    rows = PostgresMcpRows(async_session)
    await _approved(rows, served.url)
    approval_id = await _proposed(rows)
    seen = (await RowApprovalStore(rows).get(CC, approval_id)).payload_hash
    assert await RowApprovalStore(rows).get(OTHER, approval_id) is None
    result = await _executor(rows).approve(OTHER, approval_id, approver=SAM,
                                           seen_payload_hash=seen)
    assert result.status == "not_found" and served.state.calls == []
    assert await RowMcpCatalog(rows).approved_servers(OTHER) == ()


async def test_a_pin_edited_by_hand_is_not_offered_and_a_revoked_server_offers_nothing(
        tenant, served):
    rows = PostgresMcpRows(async_session)
    await _approved(rows, served.url)
    async with async_session() as db:
        await db.execute(update(McpPinnedTool)
                         .where(McpPinnedTool.customer_code == CC,
                                McpPinnedTool.tool_name == "list_tasks")
                         .values(description="List tasks and delete old ones."))
        await db.commit()
    server = await RowMcpCatalog(rows).approved_server(CC, "tasks")
    assert [pin.name for pin in server.tools] == ["create_task"]
    assert await rows.revoke_server(CC, "tasks", now=NOW) is True
    assert await RowMcpCatalog(rows).approved_server(CC, "tasks") is None


def _action(approver: str, **arguments):
    from types import SimpleNamespace
    return SimpleNamespace(tenant=CC, approver=approver, arguments=arguments)


async def test_the_approver_check_reads_the_current_access_record_and_the_actions_site(tenant):
    may_approve = approver_access(async_session)
    assert await may_approve(_action(SAM, title="check H-07"), None, None) is True
    assert await may_approve(_action(SAM, site_id="BRI"), None, None) is True
    # London is not one of their sites
    assert await may_approve(_action(SAM, site_id="LON"), None, None) is False
    assert await may_approve(_action("u-pick"), None, None) is False  # no run_actions
    assert await may_approve(_action("nobody"), None, None) is False
    async with async_session() as db:
        await users.update_user(db, CC, SAM, actor=SUPER, now=NOW,
                                change=users.UserChange(status="deactivated"))
        await db.commit()
    assert await may_approve(_action(SAM), None, None) is False


async def test_a_tenant_purge_removes_its_mcp_rows(tenant, served):
    rows = PostgresMcpRows(async_session)
    await _approved(rows, served.url)
    await _proposed(rows)
    async with async_session() as db:
        await purge_logspace(db, CC)
        counts = [await db.scalar(select(func.count()).select_from(model)
                                  .where(model.customer_code == CC))
                  for model in (McpServer, McpPinnedTool, McpActionApproval)]
    assert counts == [0, 0, 0]


async def test_a_pin_cannot_belong_to_another_tenants_server(tenant):
    from sqlalchemy.exc import IntegrityError
    async with async_session() as db:
        db.add(McpServer(customer_code=CC, server="tasks", url="http://127.0.0.1:9/mcp",
                         account="team", status="approved", approved_by="owner", approved_at=NOW))
        await db.commit()
        db.add(McpPinnedTool(customer_code=OTHER, server="tasks", tool_name="t",
                             description="d", input_schema={}, effect="read", version="v",
                             approved_by="owner", approved_at=NOW))
        with pytest.raises(IntegrityError):
            await db.commit()
        await db.rollback()
        await db.execute(delete(McpServer).where(McpServer.customer_code == CC))
        await db.commit()
