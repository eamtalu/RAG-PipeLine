"""Chunk 408: the Postgres workflow rows - `workflow_runs` and `workflow_steps`.

The same weekly-review run as the orchestrator tests, kept in Postgres: a run stopped in Review
is resumed by a second orchestrator from the stored state, a stale run is claimed exactly once,
a run id never reaches another tenant, and a tenant purge removes the tenant's workflow state.
"""

import asyncio
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError

from app.agent.orchestration.workflow_state import (
    RUNNING, RowWorkflowStore, RunRecord, StepRecord)
from app.config.database import async_session
from app.persistence.models.customer import Customer
from app.persistence.models.workflow_run import WorkflowRun, WorkflowStep
from app.services.agent_workflows.store import PostgresWorkflowRows
from app.services.logspace_cleanup import purge_logspace
from tests.test_workflow_orchestrator_chunk408 import (
    WEEKLY, Brief, FakeRunner, Week, _orchestrator)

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
        await _orchestrator(FakeRunner(review=process_dies), store).start(
            WEEKLY, Week("2026-12-21"), customer_code=CC, run_id="pg-run-1")

    runner = FakeRunner()
    later = NOW + timedelta(hours=1)
    resumed = await _orchestrator(runner, store, at=later).resume(
        WEEKLY, customer_code=CC, run_id="pg-run-1")

    assert runner.calls == ["review"]
    assert resumed.status == "done"
    assert resumed.output == Brief("stock:1 | deliveries:1 | handhelds:1")
    run, steps = await store.load(CC, "pg-run-1")
    assert (run.status, run.finished_at) == ("done", later)
    assert {key: (s.status, s.attempts) for key, s in steps.items()} == {
        "stock": ("done", 1), "deliveries": ("done", 1), "handhelds": ("done", 1),
        "review": ("done", 2)}  # the attempt the crash interrupted counts (review finding 4)
    assert steps["review"].output == {"text": "stock:1 | deliveries:1 | handhelds:1"}
    await _wipe()


async def test_a_stale_run_is_claimed_once_and_never_from_another_tenant():
    await _wipe()
    store = RowWorkflowStore(PostgresWorkflowRows(async_session))
    await store.create_run(_run("pg-run-2"))
    later, stale_before = NOW + timedelta(hours=1), NOW + timedelta(minutes=50)

    assert not await store.try_claim("other", "pg-run-2", claimed_by="b", now=later,
                                     stale_before=stale_before)
    assert await store.load("other", "pg-run-2") is None
    assert await store.try_claim(CC, "pg-run-2", claimed_by="b", now=later,
                                 stale_before=stale_before)
    assert not await store.try_claim(CC, "pg-run-2", claimed_by="c", now=later,
                                     stale_before=stale_before)
    await _wipe()


def _run(run_id: str, **over) -> RunRecord:
    values = dict(run_id=run_id, customer_code=CC, workflow="weekly_review",
                  workflow_version="2026-12-22+test", input={"start": "2026-12-21"},
                  status=RUNNING, started_at=NOW,
                  claimed_at=NOW, claimed_by="first-owner")
    return RunRecord(**{**values, **over})


def _step(run_id: str, key: str = "stock", **over) -> StepRecord:
    values = dict(run_id=run_id, customer_code=CC, key=key, stage=0, agent=key,
                  status=RUNNING, input={"start": "2026-12-21"}, started_at=NOW)
    return StepRecord(**{**values, **over})


async def test_review_a_write_from_a_process_that_lost_its_claim_is_refused_in_postgres():
    await _wipe()
    store = RowWorkflowStore(PostgresWorkflowRows(async_session))
    await store.create_run(_run("pg-run-4"))
    assert await store.save_step(_step("pg-run-4"), claimed_by="first-owner")
    later = NOW + timedelta(hours=1)
    assert await store.try_claim(CC, "pg-run-4", claimed_by="new-owner", now=later,
                                 stale_before=later - timedelta(minutes=10))

    late = _step("pg-run-4", status="done", output={"name": "stock", "lines": []},
                 finished_at=later)
    assert not await store.save_step(late, claimed_by="first-owner")
    assert not await store.renew(CC, "pg-run-4", claimed_by="first-owner", now=later)
    assert not await store.finish_run(CC, "pg-run-4", claimed_by="first-owner",
                                      status="done", finished_at=later)
    run, steps = await store.load(CC, "pg-run-4")
    assert (run.status, run.claimed_by) == ("running", "new-owner")
    assert (steps["stock"].status, steps["stock"].output) == ("running", None)
    await _wipe()


async def test_review_a_step_cannot_point_at_another_tenants_run():
    await _wipe()
    await _wipe("workflows408x")
    store = RowWorkflowStore(PostgresWorkflowRows(async_session))
    await store.create_run(_run("pg-run-5"))
    async with async_session() as db:
        db.add(WorkflowStep(run_id="pg-run-5", customer_code="workflows408x", step_key="stock",
                            stage=0, agent="stock", status=RUNNING, input={}, attempts=1,
                            started_at=NOW))
        with pytest.raises(IntegrityError, match="fk_workflow_steps_run"):
            await db.commit()
    # and a write that names the other tenant is refused before it reaches the table
    assert not await store.save_step(_step("pg-run-5", customer_code="workflows408x"),
                                     claimed_by="first-owner")
    await _wipe()


async def test_a_tenant_purge_removes_its_workflow_runs_and_steps():
    cc = "workflows408p"
    await _wipe(cc)
    async with async_session() as db:
        found = await db.execute(select(Customer.id).where(Customer.customer_code == cc))
        if found.first() is None:
            db.add(Customer(customer_code=cc, name="workflow probe", timezone="Europe/London"))
            await db.commit()
    store = RowWorkflowStore(PostgresWorkflowRows(async_session))
    await _orchestrator(FakeRunner(), store).start(WEEKLY, Week("2026-12-21"), customer_code=cc)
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
        await _orchestrator(FakeRunner(), store, at=when).start(
            WEEKLY, Week("2026-11-23"), customer_code=CC, run_id=run_id)
    # a run that never finished (its process died and nobody resumed it) goes by its start
    await store.create_run(_run("old-stuck", input={"start": "2026-11-16"},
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


def test_review2_the_postgres_reload_reads_more_steps_than_a_plan_may_have():
    from app.agent.orchestration.workflow import MAX_WORKFLOW_STEPS
    from app.services.agent_workflows.store import MAX_STEPS_PER_RUN

    assert MAX_STEPS_PER_RUN > MAX_WORKFLOW_STEPS


async def test_review2_a_stored_run_with_too_many_steps_is_refused_not_half_reloaded():
    from app.services.agent_workflows.store import MAX_STEPS_PER_RUN, TooManySteps

    await _wipe()
    rows = PostgresWorkflowRows(async_session)
    await RowWorkflowStore(rows).create_run(_run("pg-run-big"))
    async with async_session() as db:
        db.add_all(WorkflowStep(run_id="pg-run-big", customer_code=CC, step_key=f"s{i}",
                                stage=0, agent="stock", status="done", input={}, attempts=1,
                                started_at=NOW) for i in range(MAX_STEPS_PER_RUN + 1))
        await db.commit()
    with pytest.raises(TooManySteps):
        await rows.load(CC, "pg-run-big")
    await _wipe()
