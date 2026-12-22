"""The Postgres workflow rows: `workflow_runs` and `workflow_steps`.

The orchestrator hands over plain dict rows (`workflow_state.RowWorkflowStore` turns its records
into rows and back), so this module imports nothing from the agent package. Every query names
the tenant, so a run id from one tenant never reaches another tenant's run. Each call is one
short session: nothing is held open while an agent works.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Callable, Mapping

from sqlalchemy import and_, delete, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.persistence.models.workflow_run import WorkflowRun, WorkflowStep

#: a workflow has a handful of steps; this guards a load against a run gone wrong
MAX_STEPS_PER_RUN = 200
RUNNING = "running"
#: runs deleted per purge call, so one call never holds a long transaction
PURGE_BATCH = 500


class PostgresWorkflowRows:
    """Workflow runs and steps in Postgres as plain rows, one short session per call."""

    def __init__(self, session_factory: Callable[[], AsyncSession]):
        self._session_factory = session_factory

    async def create_run(self, run: Mapping) -> None:
        async with self._session_factory() as db:
            db.add(WorkflowRun(**run))
            await db.commit()

    async def save_step(self, step: Mapping) -> None:
        """Store the step over its earlier record and move the run's claim on.

        (stock running, attempt 1) then (stock done) -> one row for stock, done, attempts 1
        """
        values = dict(step)
        values["step_key"] = values.pop("key")
        statement = pg_insert(WorkflowStep).values(**values)
        changed = {k: statement.excluded[k] for k in
                   ("status", "input", "output", "attempts", "reason", "started_at",
                    "finished_at")}
        async with self._session_factory() as db:
            # Step 1: Replace the step's row in place, because one row per step is what resume
            # reads back.
            await db.execute(statement.on_conflict_do_update(
                index_elements=[WorkflowStep.run_id, WorkflowStep.step_key], set_=changed))
            # Step 2: Show this process is still working on the run, otherwise a resume
            # elsewhere could take it over while it runs.
            await db.execute(
                update(WorkflowRun)
                .where(WorkflowRun.customer_code == step["customer_code"],
                       WorkflowRun.run_id == step["run_id"])
                .values(claimed_at=step["finished_at"] or step["started_at"]))
            await db.commit()

    async def finish_run(
        self, customer_code: str, run_id: str, status: str, finished_at: datetime
    ) -> None:
        async with self._session_factory() as db:
            await db.execute(
                update(WorkflowRun)
                .where(WorkflowRun.customer_code == customer_code, WorkflowRun.run_id == run_id)
                .values(status=status, finished_at=finished_at))
            await db.commit()

    async def load(
        self, customer_code: str, run_id: str
    ) -> tuple[dict, list[dict]] | None:
        """The tenant's run and its steps. (tenant, run-1) -> ({run}, [{step}, ...]) ; else None"""
        async with self._session_factory() as db:
            run = (await db.execute(
                select(WorkflowRun).where(WorkflowRun.customer_code == customer_code,
                                          WorkflowRun.run_id == run_id))).scalar_one_or_none()
            if run is None:
                return None
            rows = (await db.execute(
                select(WorkflowStep)
                .where(WorkflowStep.customer_code == customer_code,
                       WorkflowStep.run_id == run_id)
                .order_by(WorkflowStep.stage, WorkflowStep.started_at)
                .limit(MAX_STEPS_PER_RUN))).scalars().all()
        return _run_row(run), [_step_row(row) for row in rows]

    async def try_claim(
        self, customer_code: str, run_id: str, *, now: datetime, stale_before: datetime
    ) -> bool:
        """Take over a stale running run in one UPDATE, so two processes cannot both win."""
        async with self._session_factory() as db:
            result = await db.execute(
                update(WorkflowRun)
                .where(WorkflowRun.customer_code == customer_code,
                       WorkflowRun.run_id == run_id,
                       WorkflowRun.status == RUNNING,
                       WorkflowRun.claimed_at < stale_before)
                .values(claimed_at=now))
            await db.commit()
        return result.rowcount == 1


    async def purge_once(self, *, now: datetime, retention_days: int) -> int:
        """Delete one batch of runs older than the retention, with their steps; 0 = none left.

        (now, 30) with runs finished 31 and 29 days ago -> 1 ; a run started 40 days ago that
        never finished -> deleted too, since no resume can still be coming for it
        """
        cutoff = now - timedelta(days=retention_days)
        async with self._session_factory() as db:
            # Step 1: Pick finished runs by their end and unfinished ones by their start,
            # because a run nobody resumed for a month is dead and would otherwise stay forever.
            old = (select(WorkflowRun.id)
                   .where(or_(WorkflowRun.finished_at < cutoff,
                              and_(WorkflowRun.finished_at.is_(None),
                                   WorkflowRun.started_at < cutoff)))
                   .limit(PURGE_BATCH).scalar_subquery())
            # Step 2: Delete the runs; their steps go by the foreign key's cascade.
            result = await db.execute(delete(WorkflowRun).where(WorkflowRun.id.in_(old)))
            await db.commit()
        return int(result.rowcount or 0)

def _run_row(row: WorkflowRun) -> dict:
    return {"run_id": row.run_id, "customer_code": row.customer_code, "workflow": row.workflow,
            "input": row.input, "status": row.status, "started_at": row.started_at,
            "claimed_at": row.claimed_at, "parent_run_id": row.parent_run_id,
            "finished_at": row.finished_at}


def _step_row(row: WorkflowStep) -> dict:
    return {"run_id": row.run_id, "customer_code": row.customer_code, "key": row.step_key,
            "stage": row.stage, "agent": row.agent, "status": row.status, "input": row.input,
            "started_at": row.started_at, "attempts": row.attempts, "output": row.output,
            "reason": row.reason, "finished_at": row.finished_at}
