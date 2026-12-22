"""Chunk 408: the Postgres workflow rows - `workflow_runs` and `workflow_steps`.

The same weekly-review run as the orchestrator tests, kept in Postgres: a run stopped in Review
is resumed by a second orchestrator from the stored state, a stale run is claimed exactly once,
a run id never reaches another tenant, and a tenant purge removes the tenant's workflow state.
"""

import asyncio
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import delete, select

from app.agent.orchestration.orchestrator import Orchestrator
from app.agent.orchestration.workflow_state import RUNNING, RowWorkflowStore, RunRecord
from app.config.database import async_session
from app.persistence.models.customer import Customer
from app.persistence.models.workflow_run import WorkflowRun, WorkflowStep
from app.services.agent_workflows.store import PostgresWorkflowRows
from app.services.logspace_cleanup import purge_logspace
from tests.test_workflow_orchestrator_chunk408 import (
    AGENTS, WEEKLY, Brief, FakeRunner, Week, still_allowed)

CC = "workflows408"
NOW = datetime(2026, 12, 28, 7, 0, tzinfo=timezone.utc)


async def _wipe(cc: str = CC):
    async with async_session() as db:
        await db.execute(delete(WorkflowRun).where(WorkflowRun.customer_code == cc))
        await db.commit()


async def test_a_run_stopped_in_review_is_resumed_from_postgres_without_the_workers_again():
    await _wipe()
    store = RowWorkflowStore(PostgresWorkflowRows(async_session))

    async def process_dies(given):
        raise asyncio.CancelledError()

    with pytest.raises(asyncio.CancelledError):
        await Orchestrator(AGENTS, FakeRunner(review=process_dies), store, may_resume=still_allowed, clock=lambda: NOW).start(WEEKLY, Week("2026-12-21"),
                                                    customer_code=CC, run_id="pg-run-1")

    runner = FakeRunner()
    later = NOW + timedelta(hours=1)
    resumed = await Orchestrator(AGENTS, runner, store, may_resume=still_allowed, clock=lambda: later).resume(
        WEEKLY, customer_code=CC, run_id="pg-run-1")

    assert runner.calls == ["review"]
    assert resumed.status == "done"
    assert resumed.output == Brief("stock:1 | deliveries:1 | handhelds:1")
    run, steps = await store.load(CC, "pg-run-1")
    assert (run.status, run.finished_at) == ("done", later)
    assert {key: (s.status, s.attempts) for key, s in steps.items()} == {
        "stock": ("done", 1), "deliveries": ("done", 1), "handhelds": ("done", 1),
        "review": ("done", 1)}
    assert steps["review"].output == {"text": "stock:1 | deliveries:1 | handhelds:1"}
    await _wipe()


async def test_a_stale_run_is_claimed_once_and_never_from_another_tenant():
    await _wipe()
    store = RowWorkflowStore(PostgresWorkflowRows(async_session))
    await store.create_run(RunRecord(run_id="pg-run-2", customer_code=CC, workflow="weekly_review",
                                     input={"start": "2026-12-21"}, status=RUNNING,
                                     started_at=NOW, claimed_at=NOW))
    later, stale_before = NOW + timedelta(hours=1), NOW + timedelta(minutes=50)

    assert not await store.try_claim("other", "pg-run-2", now=later, stale_before=stale_before)
    assert await store.load("other", "pg-run-2") is None
    assert await store.try_claim(CC, "pg-run-2", now=later, stale_before=stale_before)
    assert not await store.try_claim(CC, "pg-run-2", now=later, stale_before=stale_before)
    await _wipe()


async def test_a_tenant_purge_removes_its_workflow_runs_and_steps():
    cc = "workflows408p"
    await _wipe(cc)
    async with async_session() as db:
        found = await db.execute(select(Customer.id).where(Customer.customer_code == cc))
        if found.first() is None:
            db.add(Customer(customer_code=cc, name="workflow probe", timezone="Europe/London"))
            await db.commit()
    await Orchestrator(AGENTS, FakeRunner(), RowWorkflowStore(PostgresWorkflowRows(async_session)), may_resume=still_allowed, clock=lambda: NOW).start(WEEKLY, Week("2026-12-21"), customer_code=cc)
    async with async_session() as db:
        assert await purge_logspace(db, cc)
        await db.commit()
        assert (await db.execute(select(WorkflowRun.id).where(
            WorkflowRun.customer_code == cc))).all() == []
        assert (await db.execute(select(WorkflowStep.id).where(
            WorkflowStep.customer_code == cc))).all() == []


async def test_runs_older_than_the_retention_go_with_their_steps_and_newer_ones_stay():
    """Owner, 22 Dec 2026: workflow runs are kept 30 days, like conversation history."""
    await _wipe()
    rows = PostgresWorkflowRows(async_session)
    store = RowWorkflowStore(rows)
    for run_id, days_ago in (("old-done", 31), ("new-done", 29)):
        when = NOW - timedelta(days=days_ago)
        await Orchestrator(AGENTS, FakeRunner(), store, may_resume=still_allowed, clock=lambda w=when: w).start(
            WEEKLY, Week("2026-11-23"), customer_code=CC, run_id=run_id)
    # a run that never finished (its process died and nobody resumed it) goes by its start
    await store.create_run(RunRecord(run_id="old-stuck", customer_code=CC, workflow="weekly_review",
                                     input={"start": "2026-11-16"}, status=RUNNING,
                                     started_at=NOW - timedelta(days=40),
                                     claimed_at=NOW - timedelta(days=40)))

    gone = 0
    while (batch := await rows.purge_once(now=NOW, retention_days=30)):
        gone += batch
    assert gone == 2
    assert await store.load(CC, "old-done") is None
    assert await store.load(CC, "old-stuck") is None
    assert await store.load(CC, "new-done") is not None
    async with async_session() as db:
        assert (await db.execute(select(WorkflowStep.id).where(
            WorkflowStep.run_id == "old-done"))).all() == []
    await _wipe()


def test_the_retention_setting_defaults_to_thirty_days():
    from app.settings import Settings

    assert Settings.model_fields["agent_workflow_retention_days"].default == 30
