"""Gate 2 step L (chunk 418): the weekly review end to end, from a routine's firing to the
person's Results, an Approve card, and one write on the approved test MCP destination.

The owner's rules for step L, each a test below:
- Deliveries and Handhelds stay parked in a normal run: no qualifying facts, no card.
- The action path is proven with synthetic, checked facts and one explicitly configured test
  MCP tool (the test-only task server over real Streamable HTTP).
- The brief arrives without waiting for approval: the run is "sent" with its card while the
  approval is still pending and nothing has been written.
- Two Approve presses create only one test task.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import func, select

from app.agent.mcp.connection import SdkMcpConnector
from app.agent.mcp.pins import ServerApproval, pin_tool
from app.agent.mcp.rows import save_server
from app.agent.workflows.weekly_review import StepResult, WeeklyReviewRunner, workers
from app.agent.workflows.weekly_review.actions import HANDHELD_OFFLINE, LATE_DEPARTURE
from app.agent.workflows.weekly_review.contracts import Fact, Relation
from app.config.database import async_session
from app.persistence.models.customer import Customer
from app.persistence.models.mcp import McpActionApproval
from app.persistence.models.task import TeamsTask
from app.persistence.models.tenant_site import TenantSite
from app.services.access.people import users
from app.services.analytics_agent.mcp_approvals import McpApprovals
from app.services.analytics_agent.weekly_review_routine import (
    WeeklyReviewRoutine, default_step_runner)
from app.services.logspace_cleanup import purge_logspace
from app.services.mcp.rows import PostgresMcpRows
from app.services.tasks import runner as tasks_runner
from app.services.teams.contracts import Command, QuestionJob
from tests.company_fixtures import enabled_company
from tests.mcp_task_server import RunningTaskServer

CC = "routine418"
SAM = "u-sam-418"
LONDON = ZoneInfo("Europe/London")
#: Monday 28 Dec 2026, 07:00 in London: the review is about 21-27 Dec
PLANNED = datetime(2026, 12, 28, 7, 0, tzinfo=timezone.utc)
SUPER = users.Actor.system("superadmin")
TASK_TOOL = {"server": "tasks", "tool": "create_site_task", "title_argument": "title",
             "site_argument": "site_id"}


@pytest.fixture
async def tenant():
    async with async_session() as db:
        await purge_logspace(db, CC)
    async with async_session() as db:
        db.add(Customer(customer_code=CC, name=f"{CC} probe", timezone="Europe/London"))
        await db.commit()
        db.add(enabled_company(CC))
        db.add(TenantSite(customer_code=CC, site_id="BRI", name="Brighton", sort_order=1))
        await db.commit()
        await users.create_user(db, CC, SAM, actor=SUPER, now=PLANNED, send_welcome=False,
                                change=users.UserChange(display_name="Sam", role_code="ops_manager",
                                                        all_sites=True, site_ids=()))
        await db.commit()
    yield
    async with async_session() as db:
        await purge_logspace(db, CC)


@pytest.fixture
async def served():
    async with RunningTaskServer() as running:
        yield running


async def _approve_task_tool(url: str) -> None:
    """The test task server approved for the tenant, its site task write pinned as a
    company-neutral task desk about one site: the one explicitly configured test MCP tool."""
    async with SdkMcpConnector().connect(ServerApproval(CC, "tasks", url)) as connection:
        live = {tool.name: tool for tool in await connection.list_tools()}
    await save_server(PostgresMcpRows(async_session), ServerApproval(
        CC, "tasks", url, account="warehouse team test desk",
        tools=(pin_tool(live["create_site_task"], "write", site_argument="site_id",
                        is_company_neutral=True),)),
        secret_id=None, approved_by="owner", now=PLANNED)


async def _routine(*, task_tool: dict | None = TASK_TOOL) -> TeamsTask:
    """Sam's weekly review routine for Brighton, due now."""
    source = {"workflow": "weekly_review", "stock_metrics": []}
    if task_tool is not None:
        source["task_tool"] = task_tool
    async with async_session() as db:
        task = TeamsTask(customer_code=CC, owner_object_id=SAM, owner_name="Sam",
                         kind="schedule", title="Weekly review", site_id="BRI",
                         when={"every": "week", "day": "mon", "at": "07:00"},
                         next_fire_at=PLANNED, source=source, notify_bell=False)
        db.add(task)
        await db.commit()
        return task


def _observation(fact_id: str, metric: str, entity: str, start: str, end: str) -> Fact:
    """A synthetic, checked observation of the parked kinds, as their future definitions would
    state it: one thing seen at one site over one window."""
    return Fact(id=fact_id, kind="observation", metric=metric, metric_version=1, site="BRI",
                start=start, end=end, value=None, unit="", evidence_id=f"synthetic:{fact_id}",
                source="synthetic test source", mapping_version=1, adapter=None,
                adapter_version=None, fresh_at=None, read_at=None, entity=entity)


H07 = _observation("handhelds-1", HANDHELD_OFFLINE, "H-07",
                   "2026-12-24T14:00:00+00:00", "2026-12-24T16:00:00+00:00")
ROUTE14 = _observation("deliveries-1", LATE_DEPARTURE, "14",
                       "2026-12-24T14:10:00+00:00", "2026-12-24T16:10:00+00:00")


class SyntheticWeek:
    """The weekly review's own runner, with Deliveries and Handhelds answering synthetic facts
    instead of "not defined yet", and a proposer that relates the two windows."""

    def __init__(self, scope) -> None:
        self._real = default_step_runner(scope)

    async def run(self, agent, given, *, customer_code, run_id, is_last_attempt=True,
                  progress=None):
        if agent.name == "handhelds":
            return StepResult("handhelds", "ok", "", facts=(H07,))
        if agent.name == "deliveries":
            return StepResult("deliveries", "ok", "", facts=(ROUTE14,))
        if agent.name == "review":
            return await workers.review(given, _RelateTheWindows())
        return await self._real.run(agent, given, customer_code=customer_code, run_id=run_id,
                                    is_last_attempt=is_last_attempt, progress=progress)

    async def finalize(self, agent, given, *, progress, failure):
        return await self._real.finalize(agent, given, progress=progress, failure=failure)


class _RelateTheWindows:
    async def propose(self, sections):
        return [Relation(kind="correlation", fact_ids=("handhelds-1", "deliveries-1"),
                         overlap_start="2026-12-24T14:10:00+00:00",
                         overlap_end="2026-12-24T16:00:00+00:00")]


async def _fire(task: TeamsTask, routine: WeeklyReviewRoutine):
    async with async_session() as db:
        task = await db.get(TeamsTask, task.id)
        run = await tasks_runner.fire(db, task, now=PLANNED, tz=LONDON, run_query=None,
                                      enqueue=None, catch_up=timedelta(hours=6),
                                      run_workflow=routine)
        await db.commit()
        return run


async def _approvals() -> int:
    async with async_session() as db:
        return await db.scalar(select(func.count()).select_from(McpActionApproval)
                               .where(McpActionApproval.customer_code == CC))


def _press(card: dict) -> QuestionJob:
    return QuestionJob(job_id="job-418", tenant_id="t", customer_code=CC,
                       conversation_id="conv-418", question="Approve",
                       sender_object_id=SAM, sender_name="Sam", source="tab",
                       command=Command(kind="mcp_approve",
                                       payload={"approval_id": card["approval_id"],
                                                "revision": card["revision"]}))


async def test_a_normal_week_delivers_the_brief_with_no_card(tenant, served):
    """Deliveries and Handhelds are parked: nothing a task could rest on, so no card."""
    await _approve_task_tool(served.url)
    task = await _routine()
    run = await _fire(task, WeeklyReviewRoutine(async_session, clock=lambda: PLANNED))
    assert run.outcome == "sent", run.error
    assert "Deliveries: not defined yet" in run.text and "Handhelds: not defined yet" in run.text
    assert [b for b in run.blocks if b.get("type") == "approval"] == []
    assert await _approvals() == 0 and served.state.calls == []


async def test_synthetic_facts_give_one_card_and_the_brief_does_not_wait(tenant, served):
    await _approve_task_tool(served.url)
    task = await _routine()
    run = await _fire(task, WeeklyReviewRoutine(async_session, step_runner_for=SyntheticWeek,
                                                clock=lambda: PLANNED))
    # the brief is delivered now, with its card, while the approval is still pending
    assert run.outcome == "sent", run.error
    cards = [b for b in run.blocks if b.get("type") == "approval"]
    assert [c["title"] for c in cards] == ["Open a task: Check handheld H-07"]
    assert await _approvals() == 1
    assert served.state.calls == [] and served.state.tasks == {}
    # the card is the owner's alone: a channel post never carries it
    assert tasks_runner.shared_blocks(run.blocks) == [
        b for b in run.blocks if b.get("type") != "approval"]


async def test_two_approve_presses_create_only_one_test_task(tenant, served):
    await _approve_task_tool(served.url)
    task = await _routine()
    run = await _fire(task, WeeklyReviewRoutine(async_session, step_runner_for=SyntheticWeek,
                                                clock=lambda: PLANNED))
    card = next(b for b in run.blocks if b.get("type") == "approval")
    approvals = McpApprovals(async_session, clock=lambda: PLANNED + timedelta(minutes=5))
    first, second = await asyncio.gather(approvals.run(_press(card)),
                                         approvals.run(_press(card)))
    lines = sorted([first.text, second.text])
    assert lines[0].startswith("Already handled") and lines[1].startswith("Done:")
    assert list(served.state.tasks.values()) == ["Check handheld H-07"]
    assert served.state.site_calls == [{"title": "Check handheld H-07", "site_id": "BRI"}]
    assert len(served.state.calls) == 1
    # a third press later writes nothing either
    third = await approvals.run(_press(card))
    assert third.text.startswith("Already handled") and len(served.state.calls) == 1


async def test_without_a_configured_task_tool_there_is_no_card(tenant, served):
    await _approve_task_tool(served.url)
    task = await _routine(task_tool=None)
    run = await _fire(task, WeeklyReviewRoutine(async_session, step_runner_for=SyntheticWeek,
                                                clock=lambda: PLANNED))
    assert run.outcome == "sent", run.error
    assert [b for b in run.blocks if b.get("type") == "approval"] == []
    assert await _approvals() == 0


async def test_someone_else_pressing_the_card_writes_nothing(tenant, served):
    await _approve_task_tool(served.url)
    task = await _routine()
    run = await _fire(task, WeeklyReviewRoutine(async_session, step_runner_for=SyntheticWeek,
                                                clock=lambda: PLANNED))
    card = next(b for b in run.blocks if b.get("type") == "approval")
    press = _press(card).model_copy(update={"sender_object_id": "u-alex"})
    outcome = await McpApprovals(async_session, clock=lambda: PLANNED).run(press)
    assert outcome.text.startswith("Not done") and "not your approval" in outcome.text
    assert served.state.calls == []


def test_the_routine_reviews_the_full_week_before_the_firing():
    from app.services.analytics_agent.weekly_review_routine import week_before
    assert week_before(PLANNED, LONDON) == ("2026-12-21", "2026-12-27")


def test_the_real_runner_keeps_deliveries_and_handhelds_parked():
    assert set(workers.PARKED) == {"deliveries", "handhelds"}
    assert isinstance(default_step_runner(None), WeeklyReviewRunner)
