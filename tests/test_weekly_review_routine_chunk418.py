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
import uuid
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import func, select

from app.agent.mcp.connection import SdkMcpConnector
from app.agent.mcp.pins import ServerApproval, pin_tool
from app.agent.mcp.rows import save_server
from app.agent.workflows.weekly_review import StepResult, WeeklyReviewRunner, workers
from app.agent.workflows.weekly_review.contracts import HANDHELD_CHECK_DUE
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
        # the customer's role matrix is seeded on the first read of a record; seed it now, as
        # every live tenant already has it, so no firing's transaction holds its first rows
        from app.services import access
        await access.access_record_for(db, CC, SAM)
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


# since chunk 423 the task comes from the check-due observation alone, never the relation
H07 = _observation("handhelds-1", HANDHELD_CHECK_DUE, "H-07",
                   "2026-12-24T14:00:00+00:00", "2026-12-24T16:00:00+00:00")
ROUTE14 = _observation("deliveries-1", "late_departure", "14",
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
    # the delivery metrics are not published here, so Deliveries says so (chunk 422)
    assert "deliveries_on_time is not defined yet" in run.text
    assert "handhelds_offline_minutes is not defined yet" in run.text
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
    # the second press reads the stored status: being carried out, or done once confirmed,
    # never a "done" for a write nobody confirmed
    texts = [first.text, second.text]
    assert any(t.startswith("Done:") for t in texts)
    assert all(t.startswith(("Done:", "Being carried out now:")) for t in texts)
    assert list(served.state.tasks.values()) == ["Check handheld H-07"]
    assert served.state.site_calls == [{"title": "Check handheld H-07", "site_id": "BRI"}]
    assert len(served.state.calls) == 1
    # a third press later writes nothing either
    third = await approvals.run(_press(card))
    assert third.text == "Done: Open a task: Check handheld H-07"
    assert len(served.state.calls) == 1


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
    # nothing about the proposal is told to someone it is not bound to
    assert outcome.text == "That approval is not available."
    assert "H-07" not in str(outcome.blocks)
    assert served.state.calls == []


def test_the_routine_reviews_the_full_week_before_the_firing():
    from app.services.analytics_agent.weekly_review_routine import week_before
    assert week_before(PLANNED, LONDON) == ("2026-12-21", "2026-12-27")


def test_the_real_runner_reads_deliveries_and_handhelds_governed():
    # chunk 422 and chunk 423: both sections read their published metrics; none is parked
    assert workers.PARKED == {}
    assert workers.DELIVERY_METRICS == ("deliveries_on_time", "deliveries_went")
    assert workers.HANDHELD_METRICS == ("handhelds_offline_minutes", "handhelds_site_wide_outages")
    assert isinstance(default_step_runner(None), WeeklyReviewRunner)


# ---- review 1 of step L ----------------------------------------------------------------------


class CountingWeek(SyntheticWeek):
    """The synthetic week, counting each agent's runs; Review can be made to die once."""

    def __init__(self, scope, calls: list, *, review_dies: list | None = None) -> None:
        super().__init__(scope)
        self._calls = calls
        self._review_dies = review_dies if review_dies is not None else []

    async def run(self, agent, given, **kwargs):
        self._calls.append(agent.name)
        if agent.name == "review" and self._review_dies:
            self._review_dies.pop()
            raise asyncio.CancelledError()  # the process dies while Review runs
        return await super().run(agent, given, **kwargs)


async def test_an_owner_who_lost_ask_gets_no_review_and_nothing_is_read(tenant, served):
    await _approve_task_tool(served.url)
    task = await _routine()
    async with async_session() as db:
        await users.update_user(db, CC, SAM, actor=SUPER, now=PLANNED,
                                change=users.UserChange(capabilities={"ask": "no"}))
        await db.commit()
    calls: list = []
    run = await _fire(task, WeeklyReviewRoutine(
        async_session, step_runner_for=lambda scope: CountingWeek(scope, calls),
        clock=lambda: PLANNED))
    assert run.outcome == "skipped" and "may no longer ask about BRI" in run.text
    assert calls == [] and not run.blocks and await _approvals() == 0


async def test_a_restart_resumes_the_same_firing_without_reading_the_workers_again(
        tenant, served):
    """Plan test 6 through the scheduler: the process dies in Review, after the workers saved
    their sections; the next attempt of the same firing resumes and reuses them."""
    await _approve_task_tool(served.url)
    task = await _routine()
    calls: list = []
    clock = {"now": PLANNED}

    def routine():
        return WeeklyReviewRoutine(
            async_session, step_runner_for=lambda scope: CountingWeek(scope, calls,
                                                                      review_dies=dies),
            clock=lambda: clock["now"])

    dies = [True]
    with pytest.raises(asyncio.CancelledError):
        await _fire(task, routine())
    assert sorted(calls) == ["deliveries", "handhelds", "review", "stock"]
    # a moment later the other process's claim is still fresh: the firing stays due
    clock["now"] = PLANNED + timedelta(minutes=1)
    async with async_session() as db:
        again = await db.get(TeamsTask, task.id)
        postponed = await tasks_runner.fire(db, again, now=PLANNED, tz=LONDON, run_query=None,
                                            enqueue=None, catch_up=timedelta(hours=6),
                                            run_workflow=routine())
        await db.commit()
    assert postponed is None
    # past the lease, the same firing is resumed: only Review runs again
    clock["now"] = PLANNED + timedelta(minutes=11)
    calls.clear()
    run = await _fire(task, routine())
    assert run.outcome == "sent", run.error
    assert calls == ["review"]
    assert [b["title"] for b in run.blocks if b.get("type") == "approval"] == [
        "Open a task: Check handheld H-07"]
    assert await _approvals() == 1


async def test_a_post_withheld_by_its_destination_keeps_the_owners_copy(tenant, served):
    """Plan test 20: the routine's group no longer takes the run; the post alone is withheld."""
    from types import SimpleNamespace

    from app.persistence.models.task import TeamsTaskRun
    from app.persistence.models.teams_notification import TeamsNotification
    from app.services.tasks import delivery

    await _approve_task_tool(served.url)
    task = await _routine()
    run = await _fire(task, WeeklyReviewRoutine(async_session, clock=lambda: PLANNED))
    from app.persistence.models.notification_group import NotificationGroup

    async with async_session() as db:
        group = NotificationGroup(customer_code=CC, name="Stock alerts", topics=["schedule"],
                                  enabled=False)  # switched off since the run was made
        db.add(group)
        await db.flush()
        row = await db.get(TeamsTask, task.id)
        row.target, row.target_group_id = "channel", group.id
        await db.commit()
        # the delivery was queued for that group; the guard checks it at the send attempt
        reason = await delivery.guard_card(
            db, SimpleNamespace(payload={"run_id": str(run.id), "group_id": str(group.id)}))
        await db.commit()
        kept = await db.get(TeamsTaskRun, run.id)
        notices = (await db.execute(select(TeamsNotification).where(
            TeamsNotification.customer_code == CC,
            TeamsNotification.subject_id == f"post:{run.id}"))).scalars().all()
    assert reason == "its group is switched off or gone"
    assert kept.outcome == "sent" and kept.text == run.text
    assert [n.title for n in notices] == ["Weekly review: not posted to Teams"]


async def test_a_direct_channel_post_is_checked_against_its_own_channel(tenant, served,
                                                                       monkeypatch):
    """A routine posting straight to #stock has no group: the send guard asks about #stock."""
    from types import SimpleNamespace

    from app.services.tasks import delivery
    from app.services.triggers import eligibility

    asked: list = []

    async def channel_problem(db, customer_code, object_id, channel_id, *, company, site_ids):
        asked.append(str(channel_id))
        return None

    monkeypatch.setattr(eligibility, "channel_problem", channel_problem)
    task = await _routine(task_tool=None)
    run = await _fire(task, WeeklyReviewRoutine(async_session, clock=lambda: PLANNED))
    from app.persistence.models.notification import CustomerNotificationChannel

    async with async_session() as db:
        stock, other = (CustomerNotificationChannel(customer_code=CC, channel_type="teams",
                                                    name=name, config={})
                        for name in ("stock", "other"))
        db.add_all([stock, other])
        await db.flush()
        row = await db.get(TeamsTask, task.id)
        row.target_channel_id = other.id  # the routine was edited after #stock's post queued
        await db.commit()
        reason = await delivery.guard_card(
            db, SimpleNamespace(payload={"run_id": str(run.id)}), channel_row=stock)
    # the channel the delivery goes to is the one asked about, never the edited target
    assert reason is None and asked == [str(stock.id)]


async def test_a_saved_weekly_review_runs_through_tick_and_books_the_next_monday(tenant, served):
    from app.services.analytics_agent.weekly_review_routine import save_weekly_review
    from app.services.tasks import store as tasks_store

    await _approve_task_tool(served.url)
    sunday = PLANNED - timedelta(days=1)
    async with async_session() as db:
        task = await save_weekly_review(db, CC, owner_object_id=SAM, owner_name="Sam",
                                        site_id="BRI", stock_metrics=[], tz=LONDON, now=sunday,
                                        task_tool=TASK_TOOL)
        await db.commit()
    assert task.next_fire_at == PLANNED
    fired = await tasks_runner.tick(None, run_query=None, run_workflow=WeeklyReviewRoutine(
        async_session, clock=lambda: PLANNED), now=PLANNED, only=[CC])
    assert fired == {CC: 1}
    async with async_session() as db:
        runs = [run for run, _task in await tasks_store.list_runs(db, CC, SAM, since=sunday)]
        saved = await db.get(TeamsTask, task.id)
    assert [r.outcome for r in runs] == ["sent"]
    assert "deliveries_on_time is not defined yet" in runs[0].text
    assert saved.next_fire_at == PLANNED + timedelta(days=7)
    with pytest.raises(ValueError):
        async with async_session() as db:
            await save_weekly_review(db, CC, owner_object_id=SAM, owner_name="Sam",
                                     site_id="BRI", stock_metrics=["a", "a"], tz=LONDON,
                                     now=sunday)


async def test_the_host_sweep_settles_a_write_left_by_a_stopped_process(tenant, served):
    from app.agent.mcp.rows import RowApprovalStore
    from app.services.analytics_agent.mcp_approvals import sweep_due_writes

    await _approve_task_tool(served.url)
    task = await _routine()
    run = await _fire(task, WeeklyReviewRoutine(async_session, step_runner_for=SyntheticWeek,
                                                clock=lambda: PLANNED))
    card = next(b for b in run.blocks if b.get("type") == "approval")
    store = RowApprovalStore(PostgresMcpRows(async_session))
    # a process claimed the write and stopped before any call
    assert await store.try_claim(CC, card["approval_id"], claimed_by="dead", idempotency_key="k",
                                 now=PLANNED, revision=card["revision"], approver=SAM)
    later = PLANNED + timedelta(minutes=11)
    assert await sweep_due_writes(async_session, now=lambda: later) == 1
    settled = await store.get(CC, card["approval_id"])
    # no lookup and no de-duplication pinned: left for a person, nothing sent, out of the queue
    assert (settled.status, settled.next_check_at) == ("unknown", None)
    assert served.state.calls == []
    assert await sweep_due_writes(async_session, now=lambda: later + timedelta(days=1)) == 0


# ---- a saved routine reads a published metric through the scheduler ------------------------

from sqlalchemy import delete  # noqa: E402

from app.api.v1 import analytics as analytics_api  # noqa: E402
from app.persistence.models.business_dictionary import (  # noqa: E402
    DictionaryMapping, DictionaryMetric, DictionaryRoleGrant, DictionarySource, DictionaryTerm)
from app.services.business_dictionary import mappings  # noqa: E402
from app.services.business_dictionary import metrics as dictionary  # noqa: E402
from app.services.business_dictionary.mappings import MappingDraft  # noqa: E402
from app.services.business_dictionary.metrics import MetricDraft  # noqa: E402
from tests.golden.plant import BODY, fact, register_analytics_tenant, wipe_analytics  # noqa: E402

METRIC_CC, METRIC_KEY, PUBLISHER = "metric418", "fill_rate_418", "publisher-418"
METRIC_OWNER = "u-ops-418"
#: Monday 21 Sep 2026 07:00 in London: the review is about 14-20 Sep, with the 18th's picks
MONDAY = datetime(2026, 9, 21, 6, 0, tzinfo=timezone.utc)


async def _wipe_metric_tenant():
    from app.persistence.models.access import TeamsUser
    from app.persistence.models.task import TeamsTaskRun
    from app.persistence.models.workflow_run import WorkflowRun

    async with async_session() as db:
        for model in (WorkflowRun, TeamsTaskRun, TeamsTask, TeamsUser, TenantSite):
            await db.execute(delete(model).where(model.customer_code == METRIC_CC))
        await db.execute(delete(DictionaryMapping).where(
            DictionaryMapping.customer_code == METRIC_CC))
        await db.execute(delete(DictionarySource).where(DictionarySource.source_key == "wms_418"))
        await db.execute(delete(DictionaryTerm).where(DictionaryTerm.metric_key == METRIC_KEY))
        await db.execute(delete(DictionaryMetric).where(DictionaryMetric.metric_key == METRIC_KEY))
        await db.execute(delete(DictionaryRoleGrant).where(
            DictionaryRoleGrant.principal == PUBLISHER))
        await db.commit()
    await wipe_analytics(METRIC_CC)


@pytest.fixture
async def published():
    """Brighton's bread (10 ordered, 8 picked) and milk (10 ordered, 12 picked) on 18 Sep, in
    WMS company 701, the space's one enabled company; fill rate published and mapped."""
    await _wipe_metric_tenant()
    await register_analytics_tenant(METRIC_CC)
    async with async_session() as db:
        db.add(enabled_company(METRIC_CC))
        db.add(TenantSite(customer_code=METRIC_CC, site_id="BRI", name="Brighton"))
        for minutes, picked, rep in ((0, 8, "BREAD"), (1, 12, "MILK")):
            row = fact(METRIC_CC, minutes, 10, picked, rep=rep, item=f"item-{rep.lower()}")
            row.company = "701"
            db.add(row)
        await db.commit()
        await analytics_api.create_settlement(
            body={**BODY, "carry": [*BODY["carry"], "warehouse", "company"]}, backfill=True,
            customer=METRIC_CC, db=db)
    await dictionary.grant_publisher(PUBLISHER, scope="*", granted_by="server operator",
                                     now=MONDAY)
    await dictionary.create_draft(MetricDraft(
        key=METRIC_KEY, name="Fill rate 418", counts="units picked of units expected",
        grain="pick line", window="event time", missing_data="left out", unit="share",
        builder="fill_rate.2", output="fill_rate", aliases=("fill rate 418",)),
        by=PUBLISHER, now=MONDAY)
    await dictionary.approve(METRIC_KEY, 1, by=PUBLISHER, now=MONDAY)
    await dictionary.publish(METRIC_KEY, 1, by=PUBLISHER, now=MONDAY)
    await mappings.add_source("wms_418", kind="builder", adapter="report_builder:fill_rate",
                              description="WMS pick confirmations", by=PUBLISHER, now=MONDAY)
    version = await mappings.create_draft(MappingDraft(
        metric_key=METRIC_KEY, source_key="wms_418", customer_code=METRIC_CC, precedence=1),
        by=PUBLISHER, now=MONDAY)
    await mappings.approve(METRIC_CC, METRIC_KEY, "wms_418", version, by=PUBLISHER, now=MONDAY)
    await mappings.publish(METRIC_CC, METRIC_KEY, "wms_418", version, by=PUBLISHER, now=MONDAY)
    async with async_session() as db:
        await users.create_user(db, METRIC_CC, METRIC_OWNER, actor=SUPER, now=MONDAY,
                                send_welcome=False, change=users.UserChange(
                                    display_name="Ops", role_code="ops_manager",
                                    all_sites=True, site_ids=()))
        await db.commit()
        from app.services import access
        await access.access_record_for(db, METRIC_CC, METRIC_OWNER)
        await db.commit()
    yield
    await _wipe_metric_tenant()


async def test_a_saved_weekly_review_reads_a_published_metric_through_tick(published):
    from app.services.analytics_agent.weekly_review_routine import save_weekly_review
    from app.services.tasks import store as tasks_store

    async with async_session() as db:
        task = await save_weekly_review(db, METRIC_CC, owner_object_id=METRIC_OWNER,
                                        owner_name="Ops", site_id="BRI",
                                        stock_metrics=[METRIC_KEY], tz=LONDON,
                                        now=MONDAY - timedelta(days=1))
        await db.commit()
    assert task.next_fire_at == MONDAY
    fired = await tasks_runner.tick(None, run_query=None, run_workflow=WeeklyReviewRoutine(
        async_session, clock=lambda: MONDAY), now=MONDAY, only=[METRIC_CC])
    assert fired == {METRIC_CC: 1}
    async with async_session() as db:
        [(run, _task)] = await tasks_store.list_runs(db, METRIC_CC, METRIC_OWNER,
                                                     since=MONDAY - timedelta(days=1))
        saved = await db.get(TeamsTask, task.id)
    # the brief in the owner's Results states the published figure: 18 of 20 units, 90%
    assert run.outcome == "sent", run.error
    assert "fill_rate_418 at BRI, 2026-09-14 to 2026-09-20: 90%" in run.text, run.text
    assert saved.next_fire_at == MONDAY + timedelta(days=7)



async def test_losing_ask_after_the_review_ran_stops_its_delivery(tenant, served):
    from types import SimpleNamespace

    from app.persistence.models.task import TeamsTaskRun
    from app.services.tasks import delivery

    task = await _routine(task_tool=None)
    run = await _fire(task, WeeklyReviewRoutine(async_session, clock=lambda: PLANNED))
    assert run.outcome == "sent"
    async with async_session() as db:
        await users.update_user(db, CC, SAM, actor=SUPER, now=PLANNED,
                                change=users.UserChange(capabilities={"ask": "no"}))
        await db.commit()
        reason = await delivery.guard_card(db, SimpleNamespace(payload={"run_id": str(run.id)}))
        await db.commit()
        kept = await db.get(TeamsTaskRun, run.id)
    assert reason == "its owner may no longer ask about BRI"
    assert kept.outcome == "skipped" and "Stock" not in (kept.text or "")


async def test_a_post_queued_before_a_crash_names_the_retrys_ledger_row(tenant, served,
                                                                        monkeypatch):
    """The scheduler dies after the channel post was queued; the next attempt of the same
    firing has the same ledger id, so the queued post still finds its run."""
    from app.persistence.models.notification import CustomerNotificationChannel
    from app.services.triggers import eligibility

    async def no_problem(*args, **kwargs):
        return None

    monkeypatch.setattr(eligibility, "channel_problem", no_problem)
    task = await _routine(task_tool=None)
    async with async_session() as db:
        stock = CustomerNotificationChannel(customer_code=CC, channel_type="teams",
                                            name="stock", config={})
        db.add(stock)
        await db.flush()
        row = await db.get(TeamsTask, task.id)
        row.target_channel_id = stock.id
        await db.commit()
    queued: list = []

    async def enqueue_then_die(event):
        queued.append(event.payload["run_id"])  # the outbox committed this event
        raise asyncio.CancelledError()

    routine = WeeklyReviewRoutine(async_session, clock=lambda: PLANNED)
    with pytest.raises(asyncio.CancelledError):
        async with async_session() as db:
            again = await db.get(TeamsTask, task.id)
            await tasks_runner.fire(db, again, now=PLANNED, tz=LONDON, run_query=None,
                                    enqueue=enqueue_then_die, catch_up=timedelta(hours=6),
                                    run_workflow=routine)

    async def enqueue(event):
        queued.append(event.payload["run_id"])

    async with async_session() as db:
        again = await db.get(TeamsTask, task.id)
        run = await tasks_runner.fire(db, again, now=PLANNED, tz=LONDON, run_query=None,
                                      enqueue=enqueue, catch_up=timedelta(hours=6),
                                      run_workflow=routine)
        await db.commit()
    assert run.outcome == "sent" and queued == [str(run.id), str(run.id)]


def test_an_old_card_and_an_automatic_check_are_told_as_such():
    from datetime import datetime as dt

    from app.agent.mcp.approvals import Approval, ProposedAction
    from app.agent.mcp.executor import ExecutionResult
    from app.services.analytics_agent.mcp_approvals import line_of

    approval = Approval.of(ProposedAction(
        tenant=CC, server="tasks", destination="d", tool="t", tool_version="v",
        recovery_policy={}, arguments={}, approver=SAM, proposed_by="r", summary="Open a task: X",
        run_scope={"sites": ["BRI"], "company": None}), now=PLANNED)
    stale = line_of(ExecutionResult("refused", "action_changed", approval))
    assert stale.startswith("This card is out of date")
    from dataclasses import replace
    checking = replace(approval, status="unknown",
                       next_check_at=dt(2027, 1, 1, tzinfo=timezone.utc))
    assert "checked automatically" in line_of(ExecutionResult("already_handled", "unknown",
                                                              checking))
    manual = replace(approval, status="unknown")
    assert "checking by hand" in line_of(ExecutionResult("already_handled", "unknown", manual))


async def test_a_resume_under_another_company_reuses_nothing(tenant, served):
    await _approve_task_tool(served.url)
    task = await _routine()
    calls: list = []
    dies = [True]

    def routine(now):
        return WeeklyReviewRoutine(
            async_session, step_runner_for=lambda scope: CountingWeek(scope, calls,
                                                                      review_dies=dies),
            clock=lambda: now)

    with pytest.raises(asyncio.CancelledError):
        await _fire(task, routine(PLANNED))
    # the same firing is retried with another company frozen (702 became the company in use)
    async with async_session() as db:
        db.add(enabled_company(CC, "702"))
        from app.persistence.models.tenant_company import DISABLED, TenantCompany
        await db.execute(TenantCompany.__table__.update()
                         .where(TenantCompany.customer_code == CC, TenantCompany.company == "701")
                         .values(state=DISABLED))
        await db.commit()
    later = PLANNED + timedelta(minutes=11)
    routine_later = routine(later)
    result = None
    with pytest.raises(tasks_runner.RunRefused, match="scope of this firing changed"):
        result = await routine_later(task, run_id=str(uuid.uuid4()), company="702",
                                     site_ids=("BRI",), planned=PLANNED, tz=LONDON)
    assert result is None


# ---- review 3 of step L ----------------------------------------------------------------------


async def test_a_review_needs_one_concrete_company_to_be_saved_and_to_run(tenant, served):
    from app.persistence.models.tenant_company import DISABLED, TenantCompany
    from app.services.analytics_agent.weekly_review_routine import save_weekly_review

    task = await _routine(task_tool=None)
    calls: list = []
    routine = WeeklyReviewRoutine(async_session,
                                  step_runner_for=lambda scope: CountingWeek(scope, calls),
                                  clock=lambda: PLANNED)
    with pytest.raises(tasks_runner.RunRefused, match="saved company"):
        await routine(task, run_id=str(uuid.uuid4()), company=None, site_ids=("BRI",),
                      planned=PLANNED, tz=LONDON)
    assert calls == []
    async with async_session() as db:
        await db.execute(TenantCompany.__table__.update()
                         .where(TenantCompany.customer_code == CC).values(state=DISABLED))
        await db.commit()
        with pytest.raises(ValueError, match="enabled company"):
            await save_weekly_review(db, CC, owner_object_id=SAM, owner_name="Sam",
                                     site_id="BRI", stock_metrics=[], tz=LONDON, now=PLANNED)


async def test_a_group_post_is_checked_against_the_channels_own_scope(tenant, served,
                                                                      monkeypatch):

    from app.persistence.models.notification import CustomerNotificationChannel
    from app.services.groups import store as groups_store
    from app.services.groups.store import Route
    from app.services.tasks import delivery

    task = await _routine(task_tool=None)
    run = await _fire(task, WeeklyReviewRoutine(async_session, clock=lambda: PLANNED))
    async with async_session() as db:
        london = CustomerNotificationChannel(customer_code=CC, channel_type="teams",
                                             name="london-only", config={}, company="702")
        db.add(london)
        await db.commit()

    async def group_covers(*args, **kwargs):
        return None

    async def route_with_london(db, customer_code, group_id):
        return Route(channel_ids=(str(london.id),))

    monkeypatch.setattr(delivery, "check_destination", group_covers)
    monkeypatch.setattr(groups_store, "group_route", route_with_london)
    async with async_session() as db:
        reason = await delivery.delivery_refusal(db, run, task, group_id=str(uuid.uuid4()),
                                                 channel_row=london)
    # the group still says yes, but the channel itself does not cover this result
    assert reason == "the channel's settings or scope changed"


async def test_the_routines_preview_never_carries_a_workflow_brief(tenant, served):
    task = await _routine(task_tool=None)
    run = await _fire(task, WeeklyReviewRoutine(async_session, clock=lambda: PLANNED))
    async with async_session() as db:
        saved = await db.get(TeamsTask, task.id)
    assert run.outcome == "sent" and "Stock" in run.text
    assert saved.last_result["text"] == "Ready in Results."


async def test_a_post_queued_by_a_dead_attempt_is_not_sent_for_a_new_result(tenant, served,
                                                                            monkeypatch):
    """With the real outbox, for an ordinary scheduled question: the first attempt queues its
    post and dies; the retry gets another answer, queues its own post, and the dead attempt's
    post is refused at sending, so the new ledger row never vouches for an old message."""
    from sqlalchemy import select as select_

    from app.persistence.models.notification import CustomerNotificationChannel
    from app.persistence.models.notification import NotificationEvent as NotificationEventRow
    from app.services.notifications import dispatcher
    from app.services.tasks import delivery
    from app.services.triggers import eligibility

    async def no_problem(*args, **kwargs):
        return None

    monkeypatch.setattr(eligibility, "channel_problem", no_problem)
    async with async_session() as db:
        stock = CustomerNotificationChannel(customer_code=CC, channel_type="teams",
                                            name="stock", config={}, company="701",
                                            all_sites=True)
        db.add(stock)
        await db.flush()
        task = TeamsTask(customer_code=CC, owner_object_id=SAM, owner_name="Sam",
                         kind="schedule", title="Shorts", site_id="BRI",
                         query_text="How many shorts?", when={"kind": "recurring",
                                                              "weekdays": [0], "time": "07:00"},
                         next_fire_at=PLANNED, target_channel_id=stock.id, notify_bell=False)
        db.add(task)
        await db.commit()
    answers = iter(["Brighton and London: 12 shorts", "Brighton: 7 shorts"])

    async def run_query(_task):
        return {"answer": next(answers), "blocks": []}

    async def enqueue_then_die(event):
        await dispatcher.enqueue(event)  # the outbox commits in its own transaction
        raise asyncio.CancelledError()

    with pytest.raises(asyncio.CancelledError):
        async with async_session() as db:
            again = await db.get(TeamsTask, task.id)
            await tasks_runner.fire(db, again, now=PLANNED, tz=LONDON, run_query=run_query,
                                    enqueue=enqueue_then_die, catch_up=timedelta(hours=6))
    async with async_session() as db:
        again = await db.get(TeamsTask, task.id)
        run = await tasks_runner.fire(db, again, now=PLANNED, tz=LONDON, run_query=run_query,
                                      enqueue=dispatcher.enqueue, catch_up=timedelta(hours=6))
        await db.commit()
        events = (await db.execute(select_(NotificationEventRow).where(
            NotificationEventRow.customer_code == CC))).scalars().all()
        verdicts = {e.summary: await delivery.guard_card(db, e, channel_row=stock)
                    for e in events}
    assert run.outcome == "sent" and run.text == "Brighton: 7 shorts"
    assert verdicts == {
        "Brighton and London: 12 shorts": "the result was made again since this post was queued",
        "Brighton: 7 shorts": None}


# ---- review 4 of step L ----------------------------------------------------------------------


async def test_a_post_whose_run_is_gone_is_not_sent(tenant):
    from types import SimpleNamespace

    from app.services.tasks import delivery

    async with async_session() as db:
        reason = await delivery.guard_card(
            db, SimpleNamespace(payload={"run_id": str(uuid.uuid4())}))
    assert reason == "its result is no longer kept"


async def test_the_same_brief_for_a_changed_group_is_queued_for_the_new_channel(
        tenant, served, monkeypatch):
    """With the real outbox: the first attempt queues the brief for #a and dies; the group then
    holds #b instead; the retry's identical brief is queued for #b, and #a's post is withheld."""
    from sqlalchemy import select as select_

    from app.persistence.models.notification import CustomerNotificationChannel
    from app.persistence.models.notification import NotificationEvent as NotificationEventRow
    from app.persistence.models.notification_group import NotificationGroup
    from app.services.groups import store as groups_store
    from app.services.groups.store import Route
    from app.services.notifications import dispatcher
    from app.services.tasks import delivery

    async with async_session() as db:
        a, b = (CustomerNotificationChannel(customer_code=CC, channel_type="teams", name=name,
                                            config={}, company="701", all_sites=True)
                for name in ("a", "b"))
        group = NotificationGroup(customer_code=CC, name="Stock alerts", topics=["schedule"])
        db.add_all([a, b, group])
        await db.flush()
        task = await db.get(TeamsTask, (await _routine(task_tool=None)).id)
        task.target, task.target_group_id = "channel", group.id
        await db.commit()
    members = {"now": (str(a.id),)}

    async def route_now(db, customer_code, group_id):
        return Route(channel_ids=members["now"])

    async def group_covers(*args, **kwargs):
        return None

    monkeypatch.setattr(groups_store, "group_route", route_now)
    monkeypatch.setattr(delivery, "check_destination", group_covers)

    async def enqueue_then_die(event):
        await dispatcher.enqueue(event)
        raise asyncio.CancelledError()

    with pytest.raises(asyncio.CancelledError):
        async with async_session() as db:
            again = await db.get(TeamsTask, task.id)
            await tasks_runner.fire(db, again, now=PLANNED, tz=LONDON, run_query=None,
                                    enqueue=enqueue_then_die, catch_up=timedelta(hours=6),
                                    run_workflow=WeeklyReviewRoutine(async_session,
                                                                     clock=lambda: PLANNED))
    members["now"] = (str(b.id),)  # the group's channel was replaced meanwhile
    later = PLANNED + timedelta(minutes=11)
    async with async_session() as db:
        again = await db.get(TeamsTask, task.id)
        run = await tasks_runner.fire(db, again, now=PLANNED, tz=LONDON, run_query=None,
                                      enqueue=dispatcher.enqueue, catch_up=timedelta(hours=6),
                                      run_workflow=WeeklyReviewRoutine(async_session,
                                                                       clock=lambda: later))
        await db.commit()
        events = (await db.execute(select_(NotificationEventRow).where(
            NotificationEventRow.customer_code == CC))).scalars().all()
        by_target = {tuple(e.target_channel_ids or ()): e for e in events}
        verdict_a = await delivery.guard_card(db, by_target[(str(a.id),)], channel_row=a)
        verdict_b = await delivery.guard_card(db, by_target[(str(b.id),)], channel_row=b)
    assert run.outcome == "sent" and len(events) == 2
    assert verdict_a == "the channel is no longer in its group" and verdict_b is None


async def test_each_channel_gets_one_post_when_a_retry_widens_or_moves_the_group(
        tenant, served, monkeypatch):
    """With the real outbox: attempt 1 queues the brief for group G1 = (#a) and dies; the retry
    goes out for G1 = (#a, #b): #a keeps its one post, #b gets one. Then a retry for another
    group G2 with the same channels withholds G1's posts: still one post per channel."""
    from sqlalchemy import select as select_

    from app.persistence.models.notification import (
        CustomerNotificationChannel, DeliveryStatus, NotificationDelivery)
    from app.persistence.models.notification_group import NotificationGroup
    from app.services.groups import store as groups_store
    from app.services.groups.store import Route
    from app.services.notifications import dispatcher
    from app.services.tasks import delivery

    async with async_session() as db:
        a, b = (CustomerNotificationChannel(customer_code=CC, channel_type="teams", name=name,
                                            config={}, company="701", all_sites=True)
                for name in ("a", "b"))
        g1, g2 = (NotificationGroup(customer_code=CC, name=name, topics=["schedule"])
                  for name in ("G1", "G2"))
        db.add_all([a, b, g1, g2])
        await db.flush()
        task = await db.get(TeamsTask, (await _routine(task_tool=None)).id)
        task.target, task.target_group_id = "channel", g1.id
        await db.commit()
    members = {"now": (str(a.id),)}

    async def route_now(db, customer_code, group_id):
        return Route(channel_ids=members["now"])

    async def group_covers(*args, **kwargs):
        return None

    monkeypatch.setattr(groups_store, "group_route", route_now)
    monkeypatch.setattr(delivery, "check_destination", group_covers)
    routine = WeeklyReviewRoutine(async_session, clock=lambda: PLANNED)

    async def attempt(group_id, *, dies: bool):
        """One attempt of the firing; a dying one has queued its posts and stops before the
        scheduler's transaction commits, as a crash right after the outbox would."""
        async with async_session() as db:
            again = await db.get(TeamsTask, task.id)
            again.target_group_id = group_id
            await db.flush()
            await tasks_runner.fire(db, again, now=PLANNED, tz=LONDON, run_query=None,
                                    enqueue=dispatcher.enqueue, catch_up=timedelta(hours=6),
                                    run_workflow=routine)
            if dies:
                await db.rollback()
                return
            await db.commit()

    async def unsent_per_channel() -> dict:
        async with async_session() as db:
            rows = (await db.execute(select_(NotificationDelivery.channel_id).where(
                NotificationDelivery.status != DeliveryStatus.suppressed.value,
                NotificationDelivery.channel_id.in_([a.id, b.id])))).scalars().all()
        return {name: sum(1 for r in rows if r == c.id) for name, c in (("a", a), ("b", b))}

    await attempt(g1.id, dies=True)                   # G1 = (#a), dies after queueing
    members["now"] = (str(a.id), str(b.id))
    await attempt(g2.id, dies=True)                   # G2 = (#a, #b), dies after queueing
    await attempt(g1.id, dies=False)                  # G1 = (#a, #b), goes through
    assert await unsent_per_channel() == {"a": 1, "b": 1}


# ---- review 6 of step L ----------------------------------------------------------------------


async def _direct_routine_with_channel(*, enabled: bool):
    from app.persistence.models.notification import CustomerNotificationChannel

    async with async_session() as db:
        channel = CustomerNotificationChannel(customer_code=CC, channel_type="teams", name="a",
                                              config={}, company="701", all_sites=True,
                                              enabled=enabled)
        db.add(channel)
        await db.flush()
        task = await db.get(TeamsTask, (await _routine(task_tool=None)).id)
        task.target_channel_id = channel.id
        await db.commit()
        return task, channel


async def _unsent(channel) -> int:
    from sqlalchemy import func as func_
    from sqlalchemy import select as select_

    from app.persistence.models.notification import DeliveryStatus, NotificationDelivery

    async with async_session() as db:
        return await db.scalar(select_(func_.count()).select_from(NotificationDelivery).where(
            NotificationDelivery.channel_id == channel.id,
            NotificationDelivery.status != DeliveryStatus.suppressed.value))


async def _attempt(task, *, dies: bool, before=None):
    from app.services.notifications import dispatcher

    async with async_session() as db:
        again = await db.get(TeamsTask, task.id)
        if before is not None:
            before(again)
        await db.flush()
        run = await tasks_runner.fire(db, again, now=PLANNED, tz=LONDON, run_query=None,
                                      enqueue=dispatcher.enqueue, catch_up=timedelta(hours=6),
                                      run_workflow=WeeklyReviewRoutine(async_session,
                                                                       clock=lambda: PLANNED))
        if dies:
            await db.rollback()
            return None
        await db.commit()
        return run


async def test_a_retry_to_results_only_withholds_the_dead_attempts_post(tenant, served,
                                                                       monkeypatch):
    from app.services.triggers import eligibility

    async def no_problem(*args, **kwargs):
        return None

    monkeypatch.setattr(eligibility, "channel_problem", no_problem)
    task, channel = await _direct_routine_with_channel(enabled=True)
    await _attempt(task, dies=True)                     # #a's post queued, then the crash
    assert await _unsent(channel) == 1

    def results_only(row):
        row.target_channel_id = None                     # the owner switched to Results only

    run = await _attempt(task, dies=False, before=results_only)
    assert run.outcome == "sent" and "Stock" in run.text  # the brief is in Results
    assert await _unsent(channel) == 0                    # and nothing goes to #a


async def test_a_channel_that_was_off_gets_its_one_post_on_the_retry(tenant, served,
                                                                    monkeypatch):
    from app.persistence.models.notification import CustomerNotificationChannel
    from app.services.notifications import dispatcher
    from app.services.triggers import eligibility

    async def no_problem(*args, **kwargs):
        return None

    monkeypatch.setattr(eligibility, "channel_problem", no_problem)
    task, channel = await _direct_routine_with_channel(enabled=False)
    await _attempt(task, dies=True)                     # queued while #a was switched off
    assert await _unsent(channel) == 0
    async with async_session() as db:
        row = await db.get(CustomerNotificationChannel, channel.id)
        row.enabled = True
        await db.commit()
    run = await _attempt(task, dies=False)
    assert run.outcome == "sent" and await _unsent(channel) == 1
    # publishing the same post once more adds nothing
    from sqlalchemy import select as select_

    from app.persistence.models.notification import NotificationEvent as NotificationEventRow
    async with async_session() as db:
        event = (await db.execute(select_(NotificationEventRow).where(
            NotificationEventRow.customer_code == CC))).scalars().one()
    assert await dispatcher.enqueue(dispatcher._event_from_row(event)) == []
    assert await _unsent(channel) == 1


# ---- chunk 423 part 2: daily and weekly reviews (owner, 23 Dec 2026) ----

def test_c423_the_period_before_a_firing_is_yesterday_or_last_week():
    from app.services.analytics_agent.weekly_review_routine import period_before

    monday = datetime(2026, 12, 28, 7, 0, tzinfo=LONDON)
    assert period_before(monday, LONDON, "week") == ("2026-12-21", "2026-12-27")
    assert period_before(monday, LONDON, "day") == ("2026-12-27", "2026-12-27")
    with pytest.raises(ValueError):
        period_before(monday, LONDON, "month")


async def test_c423_a_daily_review_fires_every_day_and_reviews_yesterday(tenant, served):
    from app.services.analytics_agent.weekly_review_routine import save_weekly_review
    from app.services.tasks import store as tasks_store

    sunday = PLANNED - timedelta(days=1)
    async with async_session() as db:
        task = await save_weekly_review(db, CC, owner_object_id=SAM, owner_name="Sam",
                                        site_id="BRI", stock_metrics=[], tz=LONDON, now=sunday,
                                        period="day")
        await db.commit()
    assert task.title == "Daily review" and task.source["period"] == "day"
    assert task.next_fire_at == PLANNED
    fired = await tasks_runner.tick(None, run_query=None, run_workflow=WeeklyReviewRoutine(
        async_session, clock=lambda: PLANNED), now=PLANNED, only=[CC])
    assert fired == {CC: 1}
    async with async_session() as db:
        runs = [run for run, _task in await tasks_store.list_runs(db, CC, SAM, since=sunday)]
        saved = await db.get(TeamsTask, task.id)
    assert runs[0].text.startswith("Daily review, BRI, 2026-12-27")
    assert saved.next_fire_at == PLANNED + timedelta(days=1)


async def test_c423_a_weekly_review_names_its_week_and_an_unknown_period_is_refused(tenant):
    from app.services.analytics_agent.weekly_review_routine import save_weekly_review

    async with async_session() as db:
        task = await save_weekly_review(db, CC, owner_object_id=SAM, owner_name="Sam",
                                        site_id="BRI", stock_metrics=[], tz=LONDON,
                                        now=PLANNED - timedelta(days=1))
        assert task.title == "Weekly review" and task.source["period"] == "week"
        with pytest.raises(ValueError):
            await save_weekly_review(db, CC, owner_object_id=SAM, owner_name="Sam",
                                     site_id="BRI", stock_metrics=[], tz=LONDON,
                                     now=PLANNED, period="fortnight")
        await db.rollback()


async def test_c423_an_edit_keeps_a_review_on_its_own_cadence(tenant):
    """Codex P5: a time-only edit that arrives as 'once only' must not turn a Daily review into
    a one-off, and a weekly review keeps one weekday."""
    from app.services.analytics_agent.weekly_review_routine import save_weekly_review
    from app.services.tasks import store as tasks_store

    sunday = PLANNED - timedelta(days=1)
    async with async_session() as db:
        daily = await save_weekly_review(db, CC, owner_object_id=SAM, owner_name="Sam",
                                         site_id="BRI", stock_metrics=[], tz=LONDON, now=sunday,
                                         period="day")
        weekly = await save_weekly_review(db, CC, owner_object_id=SAM, owner_name="Sam",
                                          site_id="BRI", stock_metrics=[], tz=LONDON, now=sunday)
        once = {"kind": "once", "at": (PLANNED + timedelta(hours=2)).isoformat()}
        with pytest.raises(ValueError, match="every day"):
            tasks_store.apply(daily, "edit", {"when": once}, now=sunday, tz=LONDON)
        with pytest.raises(ValueError, match="every day"):
            tasks_store.apply(daily, "edit", {"when": {"kind": "recurring", "weekdays": [0, 1, 2, 3, 4],
                                                       "time": "07:00"}}, now=sunday, tz=LONDON)
        with pytest.raises(ValueError, match="one day a week"):
            tasks_store.apply(weekly, "edit", {"when": {"kind": "recurring", "weekdays": [0, 3],
                                                        "time": "07:00"}}, now=sunday, tz=LONDON)
        tasks_store.apply(daily, "edit", {"when": {"kind": "recurring", "weekdays": list(range(7)),
                                                   "time": "06:30"}}, now=sunday, tz=LONDON)
        assert daily.when["time"] == "06:30" and daily.when["kind"] == "recurring"
        await db.rollback()


async def test_c423_plan_again_and_copy_refuse_a_review_with_a_reason(tenant):
    """Codex P5: copying a review used to drop its workflow and fail as 'a schedule needs the
    question it runs'; a review is set up again, so the copy is refused in plain words."""
    from app.services.analytics_agent.weekly_review_routine import save_weekly_review
    from app.services.tasks import store as tasks_store

    sunday = PLANNED - timedelta(days=1)
    async with async_session() as db:
        daily = await save_weekly_review(db, CC, owner_object_id=SAM, owner_name="Sam",
                                         site_id="BRI", stock_metrics=[], tz=LONDON, now=sunday,
                                         period="day")
        with pytest.raises(ValueError, match="cannot be copied"):
            await tasks_store.copy_from(db, daily, overrides={}, tz=LONDON, now=sunday,
                                        created_via="plan_again")
        await db.rollback()
