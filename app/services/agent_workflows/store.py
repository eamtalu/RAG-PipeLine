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

#: more than a plan may have (`workflow.MAX_WORKFLOW_STEPS`, 100), so a load never cuts a run
#: short; a run with more rows than this is refused loudly rather than half reloaded
MAX_STEPS_PER_RUN = 200


class TooManySteps(RuntimeError):
    """A stored run has more steps than a reload reads; resuming it would lose some."""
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

    async def save_step(self, step: Mapping, *, claimed_by: str) -> bool:
        """Store the step over its earlier record if this token owns the run; False if not.

        (stock done, owner's token) -> True, one row for stock, the claim renewed ;
        (a token that lost the claim) -> False, nothing written
        """
        values = dict(step)
        values["step_key"] = values.pop("key")
        statement = pg_insert(WorkflowStep).values(**values)
        changed = {k: statement.excluded[k] for k in
                   ("status", "input", "output", "attempts", "failure", "started_at",
                    "finished_at")}
        async with self._session_factory() as db:
            # Step 1: Renew the claim only where this token still owns the running run, and
            # write nothing otherwise, so a process that was taken over cannot overwrite.
            if not await _renew(db, step["customer_code"], step["run_id"], claimed_by,
                                step["finished_at"] or step["started_at"]):
                await db.rollback()
                return False
            # Step 2: Replace the step's row in place, inside the same transaction, because one
            # row per step in the tenant is what resume reads back.
            await db.execute(statement.on_conflict_do_update(
                index_elements=[WorkflowStep.customer_code, WorkflowStep.run_id,
                                WorkflowStep.step_key],
                set_=changed))
            await db.commit()
        return True

    async def renew(self, customer_code: str, run_id: str, *, claimed_by: str,
                    now: datetime) -> bool:
        async with self._session_factory() as db:
            renewed = await _renew(db, customer_code, run_id, claimed_by, now)
            await db.commit()
        return renewed

    async def finish_run(self, customer_code: str, run_id: str, *, claimed_by: str,
                         status: str, finished_at: datetime) -> bool:
        async with self._session_factory() as db:
            result = await db.execute(
                update(WorkflowRun)
                .where(*_owned(customer_code, run_id, claimed_by))
                .values(status=status, finished_at=finished_at))
            await db.commit()
        return result.rowcount == 1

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
                .limit(MAX_STEPS_PER_RUN + 1))).scalars().all()
        # a cut-off list would make finished steps look unfinished and run them again
        if len(rows) > MAX_STEPS_PER_RUN:
            raise TooManySteps(f"run {run_id!r} has more than {MAX_STEPS_PER_RUN} steps")
        return _run_row(run), [_step_row(row) for row in rows]

    async def try_claim(self, customer_code: str, run_id: str, *, claimed_by: str,
                        now: datetime, stale_before: datetime) -> bool:
        """Take over a stale running run in one UPDATE, so two processes cannot both win."""
        async with self._session_factory() as db:
            result = await db.execute(
                update(WorkflowRun)
                .where(WorkflowRun.customer_code == customer_code,
                       WorkflowRun.run_id == run_id,
                       WorkflowRun.status == RUNNING,
                       WorkflowRun.claimed_at < stale_before)
                .values(claimed_at=now, claimed_by=claimed_by))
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


def _owned(customer_code: str, run_id: str, claimed_by: str) -> tuple:
    """The conditions that the run is running and owned by this token, in this tenant."""
    return (WorkflowRun.customer_code == customer_code, WorkflowRun.run_id == run_id,
            WorkflowRun.status == RUNNING, WorkflowRun.claimed_by == claimed_by)


async def _renew(db: AsyncSession, customer_code: str, run_id: str, claimed_by: str,
                 now: datetime) -> bool:
    """Move the owner's claim on in this transaction; False when the token no longer owns it."""
    result = await db.execute(
        update(WorkflowRun).where(*_owned(customer_code, run_id, claimed_by))
        .values(claimed_at=now))
    return result.rowcount == 1

def _run_row(row: WorkflowRun) -> dict:
    return {"run_id": row.run_id, "customer_code": row.customer_code, "workflow": row.workflow,
            "workflow_version": row.workflow_version,
            "input": row.input, "status": row.status, "started_at": row.started_at,
            "claimed_at": row.claimed_at, "claimed_by": row.claimed_by,
            "parent_run_id": row.parent_run_id,
            "finished_at": row.finished_at}


def _step_row(row: WorkflowStep) -> dict:
    return {"run_id": row.run_id, "customer_code": row.customer_code, "key": row.step_key,
            "stage": row.stage, "agent": row.agent, "status": row.status, "input": row.input,
            "started_at": row.started_at, "attempts": row.attempts, "output": row.output,
            "failure": row.failure, "finished_at": row.finished_at}
