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
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import delete, func, select, update

from app.agent.capabilities.registry import ToolRegistry
from app.agent.mcp.approvals import DONE
from app.agent.mcp.connection import SdkMcpConnector
from app.agent.mcp.executor import ApprovedActionExecutor
from app.agent.mcp.namespace import mcp_namespaces
from app.agent.mcp.pins import ServerApproval, pin_tool
from app.agent.mcp.pins import PinnedTool
from app.agent.mcp.rows import RowApprovalStore, RowMcpCatalog, save_server
from app.config.database import async_session
from app.persistence.models.customer import Customer
from app.persistence.models.mcp import McpActionApproval, McpPinnedTool, McpServer
from app.persistence.models.tenant_site import TenantSite
from app.services.access.people import users
from app.services.logspace_cleanup import purge_logspace
from app.services.mcp.host import (
    MCP_TOKEN_KIND, approver_access, reader_access, run_scope, server_token, token_owner)
from app.services.scoped_data import DataScope
from app.services.mcp.rows import PostgresMcpRows
from tests.agent_helpers import context_for, request_for
from tests.company_fixtures import COMPANY, enabled_company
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
        # every real data space has one enabled company; so does this one
        db.add(enabled_company(CC))
        await db.commit()
        db.add(TenantSite(customer_code=CC, site_id="BRI", name="Brighton", sort_order=1))
        await db.commit()
        # Sam sees every site; Bri is a supervisor of Brighton only; Pat may not run actions
        for object_id, role, every_site in ((SAM, "ops_manager", True),
                                            ("u-bri", "supervisor", False),
                                            ("u-pick", "picker", False)):
            await users.create_user(db, CC, object_id, actor=SUPER, now=NOW, send_welcome=False,
                                    change=users.UserChange(
                                        display_name="Test Person", role_code=role,
                                        all_sites=every_site,
                                        site_ids=() if every_site else ("BRI",)))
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
    # a task desk handles no company's data, as the person who pins it confirms
    pins = (pin_tool(live["list_tasks"], "read", is_company_neutral=True),
            pin_tool(live["create_task"], "write", is_company_neutral=True))
    await save_server(rows, ServerApproval(CC, "tasks", url, tools=pins,
                                           account="warehouse team"),
                      secret_id=None, approved_by="owner", now=NOW)


def _executor(rows: PostgresMcpRows) -> ApprovedActionExecutor:
    return ApprovedActionExecutor(
        store=RowApprovalStore(rows), catalog=RowMcpCatalog(rows),
        connector=SdkMcpConnector(), may_approve=approver_access(async_session),
        clock=lambda: NOW)


async def _proposed(rows: PostgresMcpRows, title: str = "check H-07") -> str:
    """Sam's run proposes a task through the registry; the approval id."""
    catalog = RowMcpCatalog(rows)
    extra = await mcp_namespaces(CC, catalog=catalog, connector=SdkMcpConnector(),
                                 run_scope=run_scope,
                                 may_read=reader_access(async_session),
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
    seen = (await RowApprovalStore(rows).get(CC, approval_id)).revision
    # two processes, each with its own executor, as two consumers would be
    results = await asyncio.gather(*(
        _executor(rows).approve(CC, approval_id, approver=SAM, seen_revision=seen)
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
        summary=approval.summary, run_scope=approval.run_scope)


async def test_an_approval_id_never_reaches_another_tenant(tenant, served):
    rows = PostgresMcpRows(async_session)
    await _approved(rows, served.url)
    approval_id = await _proposed(rows)
    seen = (await RowApprovalStore(rows).get(CC, approval_id)).revision
    assert await RowApprovalStore(rows).get(OTHER, approval_id) is None
    result = await _executor(rows).approve(OTHER, approval_id, approver=SAM,
                                           seen_revision=seen)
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


def _action(approver: str, *, scope=None, **arguments):
    from types import SimpleNamespace
    return SimpleNamespace(tenant=CC, approver=approver, arguments=arguments,
                           run_scope=scope or {"sites": ["all"], "company": None})


#: a read about no one site, handling no company's data
NO_SITE = PinnedTool("list_tasks", "List", {}, is_company_neutral=True)
SITED = PinnedTool("create_task", "Open", {"type": "object", "properties": {
    "title": {"type": "string"}, "site_id": {"type": "string"}},
    "required": ["title", "site_id"]}, "write", site_argument="site_id",
    is_company_neutral=True)
UNSITED = PinnedTool("create_task", "Open", {"type": "object", "properties": {
    "title": {"type": "string"}, "site_id": {"type": "string"}}}, "write",
    is_company_neutral=True)


async def test_the_approver_check_uses_the_declared_site_and_the_current_record(tenant):
    may_approve = approver_access(async_session)
    assert await may_approve(_action("u-bri", title="x", site_id="BRI"), None, SITED) is True
    # London is not one of their sites
    assert await may_approve(_action("u-bri", title="x", site_id="LON"), None, SITED) is False
    # a site argument the pin does not declare is never guessed: the tool needs every site
    assert await may_approve(_action("u-bri", title="x", site_id="BRI"), None, UNSITED) is False
    assert await may_approve(_action(SAM, title="x"), None, UNSITED) is True
    assert await may_approve(_action("u-pick", site_id="BRI"), None, SITED) is False
    assert await may_approve(_action("nobody", site_id="BRI"), None, SITED) is False
    async with async_session() as db:
        await users.update_user(db, CC, SAM, actor=SUPER, now=NOW,
                                change=users.UserChange(status="deactivated"))
        await db.commit()
    assert await may_approve(_action(SAM, title="x"), None, UNSITED) is False


async def test_the_reader_check_uses_the_declared_site(tenant):
    may_read = reader_access(async_session)
    sited_read = PinnedTool("list_tasks", "List", {}, "read", site_argument="site_id",
                            is_company_neutral=True)
    every = {"sites": ["all"], "company": None}
    assert await may_read(CC, "u-bri", sited_read, {"site_id": "BRI"}, every) is True
    assert await may_read(CC, "u-bri", sited_read, {"site_id": "LON"}, every) is False
    assert await may_read(CC, "u-bri", NO_SITE, {}, every) is False
    assert await may_read(CC, SAM, NO_SITE, {}, every) is True


async def test_a_call_never_goes_beyond_the_runs_own_sites(tenant):
    """Sam sees every site, but a Brighton-only workflow of Sam's never reaches London."""
    may_read, may_approve = reader_access(async_session), approver_access(async_session)
    sited_read = PinnedTool("list_tasks", "List", {}, "read", site_argument="site_id",
                            is_company_neutral=True)
    brighton = run_scope(DataScope(CC, all_sites=True, selected_site="BRI"))
    assert brighton == {"sites": ["BRI"], "company": None}
    assert await may_read(CC, SAM, sited_read, {"site_id": "BRI"}, brighton) is True
    assert await may_read(CC, SAM, sited_read, {"site_id": "LON"}, brighton) is False
    # a tool about no one site would reach every site, which a Brighton-only run may not
    assert await may_read(CC, SAM, NO_SITE, {}, brighton) is False
    assert await may_approve(_action(SAM, scope=brighton, title="x", site_id="LON"), None,
                             SITED) is False
    assert await may_approve(_action(SAM, scope=brighton, title="x", site_id="BRI"), None,
                             SITED) is True
    assert run_scope(None)["sites"] == []
    assert run_scope(DataScope(CC, closed_reason="no sites"))["sites"] == []
    assert run_scope(DataScope.for_system(CC)) == {"sites": ["all"], "company": None}


async def test_a_server_token_is_revealed_only_for_its_own_server(tenant):
    from app.services.secrets.secret_store import put
    async with async_session() as db:
        own = await put(db, customer_code=CC, kind=MCP_TOKEN_KIND, owner=token_owner("tasks"),
                        plaintext="tasks-token")
        other = await put(db, customer_code=CC, kind=MCP_TOKEN_KIND,
                          owner=token_owner("tickets"), plaintext="tickets-token")
        webhook = await put(db, customer_code=CC, kind="webhook_url", owner="channel:1",
                            plaintext="https://example.invalid/hook")
        await db.commit()
    token_for = server_token(async_session)
    assert await token_for(CC, "tasks", str(own)) == "tasks-token"
    assert await token_for(CC, "tasks", str(other)) is None
    assert await token_for(CC, "tasks", str(webhook)) is None
    assert await token_for(OTHER, "tasks", str(own)) is None
    assert await token_for(CC, "tasks", "not-an-id") is None


async def test_two_first_approvals_at_once_leave_one_consistent_server(tenant, served):
    rows = PostgresMcpRows(async_session)
    async with SdkMcpConnector().connect(ServerApproval(CC, "tasks", served.url)) as connection:
        live = {tool.name: tool for tool in await connection.list_tools()}
    one = ServerApproval(CC, "tasks", served.url, account="team one",
                         tools=(pin_tool(live["list_tasks"], "read"),))
    two = ServerApproval(CC, "tasks", served.url, account="team two",
                         tools=(pin_tool(live["create_task"], "write"),))
    await asyncio.gather(*(save_server(rows, a, secret_id=None, approved_by="owner", now=NOW)
                           for a in (one, two)))
    stored = await RowMcpCatalog(rows).approved_server(CC, "tasks")
    # whichever won, its account comes with its own pins, never the other's
    assert (stored.account, [p.name for p in stored.tools]) in (
        ("team one", ["list_tasks"]), ("team two", ["create_task"]))


async def test_an_inconsistent_server_is_refused_before_any_row_is_written(tenant):
    rows = PostgresMcpRows(async_session)
    write = PinnedTool("create_task", "Open", {"type": "object", "properties": {
        "title": {"type": "string"}, "key": {"type": "string"}}, "required": ["title", "key"]},
        "write", "key", lookup_tool="create_task")
    with pytest.raises(ValueError, match="not a pinned read tool"):
        await save_server(rows, ServerApproval(CC, "tasks", "http://127.0.0.1:9/mcp",
                                               tools=(write,), account="team"),
                          secret_id=None, approved_by="owner", now=NOW)
    assert await RowMcpCatalog(rows).approved_server(CC, "tasks") is None


async def test_the_postgres_sweep_returns_due_writes_only(tenant, served):
    rows = PostgresMcpRows(async_session)
    await _approved(rows, served.url)
    approval_id = await _proposed(rows)
    store = RowApprovalStore(rows)
    row = await store.get(CC, approval_id)
    assert await store.try_claim(CC, approval_id, claimed_by="p1", idempotency_key="k", now=NOW,
                                 revision=row.revision, approver=row.approver)
    later = NOW + timedelta(minutes=11)
    assert await rows.due(CC, now=later, stale_before=later - timedelta(minutes=10)) == [
        approval_id]
    # recorded unknown with no next check: only a person can settle it
    assert await store.finish(CC, approval_id, claimed_by="p1", status="unknown",
                              outcome={"reason": "no_idempotency_guarantee"}, now=later)
    assert await rows.due(CC, now=later + timedelta(days=1), stale_before=later) == []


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


async def test_a_long_but_valid_policy_is_stored_and_proposed(tenant, served):
    """Long argument and lookup names fit: the policy is stored as JSON, not a short text."""
    rows = PostgresMcpRows(async_session)
    long_key = "k" * 50
    write = PinnedTool("create_task", "Open", {"type": "object", "properties": {
        "title": {"type": "string"}, long_key: {"type": "string"}, "s" * 50: {"type": "string"}},
        "required": ["title", long_key, "s" * 50]}, "write", long_key, lookup_tool="l" * 30,
        site_argument="s" * 50)
    lookup = PinnedTool("l" * 30, "Find", {"type": "object", "properties": {
        long_key: {"type": "string"}}, "required": [long_key]}, "read")
    server = ServerApproval(CC, "tasks", served.url, tools=(write, lookup), account="team")
    await save_server(rows, server, secret_id=None, approved_by="owner", now=NOW)
    from app.agent.mcp.approvals import ProposedAction
    stored = await RowMcpCatalog(rows).approved_server(CC, "tasks")
    approval = await _executor(rows).propose(ProposedAction(
        tenant=CC, server="tasks", destination=stored.destination, tool="create_task",
        tool_version=write.version, recovery_policy=stored.recovery_policy(write),
        arguments={"title": "x", "s" * 50: "BRI"}, approver=SAM, proposed_by="run-1",
        summary="x", run_scope={"sites": ["all"], "company": None}))
    assert (await RowApprovalStore(rows).get(CC, approval.approval_id)).recovery_policy == (
        stored.recovery_policy(write))


async def test_a_run_of_one_company_reaches_only_tools_that_name_that_company(tenant):
    may_read = reader_access(async_session)
    of_701 = {"sites": ["all"], "company": "701"}
    no_company = PinnedTool("list_tasks", "List", {}, "read")
    by_company = PinnedTool("list_tasks", "List", {}, "read", company_argument="company")
    assert await may_read(CC, SAM, no_company, {}, of_701) is False
    assert await may_read(CC, SAM, by_company, {"company": "702"}, of_701) is False
    assert await may_read(CC, SAM, by_company, {"company": "701"}, of_701) is True
    assert run_scope(DataScope(CC, all_sites=True, company="701")) == of_701


async def test_postgres_postpones_a_failing_due_write_and_then_leaves_it(tenant, served):
    rows = PostgresMcpRows(async_session)
    await _approved(rows, served.url)
    approval_id = await _proposed(rows)
    store = RowApprovalStore(rows)
    row = await store.get(CC, approval_id)
    await store.try_claim(CC, approval_id, claimed_by="dead", idempotency_key="k", now=NOW,
                          revision=row.revision, approver=row.approver)
    later = NOW + timedelta(minutes=11)
    for failures in range(1, 6):
        assert await store.postpone(CC, approval_id, now=later,
                                    stale_before=later - timedelta(minutes=10),
                                    retry_at=later, max_failures=5)
    row = await store.get(CC, approval_id)
    assert (row.status, row.check_failures, row.next_check_at) == ("unknown", 5, None)
    assert await rows.due(CC, now=later + timedelta(days=1), stale_before=later) == []


async def test_a_company_disabled_after_the_proposal_blocks_the_write(tenant, served):
    """The run was of company 701; an admin disables 701 before Sam presses Approve."""
    from app.persistence.models.tenant_company import DISABLED, TenantCompany
    may_approve = approver_access(async_session)
    by_company = PinnedTool("create_task", "Open", {}, "write", company_argument="company")
    of_701 = {"sites": ["all"], "company": COMPANY}
    assert await may_approve(_action(SAM, scope=of_701, company=COMPANY), None,
                             by_company) is True
    async with async_session() as db:
        await db.execute(update(TenantCompany).where(TenantCompany.customer_code == CC)
                         .values(state=DISABLED))
        await db.commit()
    assert await may_approve(_action(SAM, scope=of_701, company=COMPANY), None,
                             by_company) is False


async def test_a_run_of_one_selected_company_stays_valid_when_two_are_enabled(tenant):
    may_approve = approver_access(async_session)
    by_company = PinnedTool("create_task", "Open", {}, "write", company_argument="company")
    async with async_session() as db:
        db.add(enabled_company(CC, "702"))
        await db.commit()
    of_701 = {"sites": ["all"], "company": COMPANY}
    assert await may_approve(_action(SAM, scope=of_701, company=COMPANY), None,
                             by_company) is True
    assert await may_approve(_action(SAM, scope=of_701, company="702"), None,
                             by_company) is False
