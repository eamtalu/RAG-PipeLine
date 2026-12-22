"""Workflow state: one record per run and one per step, kept so a stopped run can be resumed.

The orchestrator writes a step's record when an attempt starts and again when it ends, with the
typed result as plain data (`Recordable.to_record`). On resume the ended steps are read back:
finished ones are reused, failed ones stay failed, and an interrupted one continues from its
stored attempt count.

A run is owned by one process at a time. The owner holds a claim token (`claimed_by`) and
renews `claimed_at` while it works; every write names the token, and a write by a process that
lost the claim is refused, so a slow process taken over by another can never overwrite it.

`WorkflowStore` is the port the orchestrator uses. `InMemoryWorkflowStore` is the twin for
tests. `RowWorkflowStore` puts the port over `WorkflowRows`, a store of plain dict rows: the
Postgres rows (`app/services/agent_workflows/store.py`, tables `workflow_runs` and
`workflow_steps`) therefore import nothing from the agent package, which keeps the agent stack
separable from the rest of the backend.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, replace
from datetime import datetime
from typing import Mapping, Protocol

#: a run is running until it ends done (every step), partial (some missing) or failed
RUNNING, DONE, PARTIAL, FAILED = "running", "done", "partial", "failed"


@dataclass(frozen=True, slots=True)
class RunRecord:
    run_id: str
    customer_code: str
    workflow: str
    #: the plan version and agents' fingerprint it started under (`workflow.plan_version`)
    workflow_version: str
    input: dict
    status: str
    started_at: datetime
    #: when the owning process last showed it is working on the run
    claimed_at: datetime
    #: the owning process's claim token; only it may write the run's steps and ending
    claimed_by: str
    #: what started the run, such as a schedule's firing; None when started by hand
    parent_run_id: str | None = None
    finished_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class StepRecord:
    run_id: str
    customer_code: str
    key: str
    stage: int
    agent: str
    #: running, done or failed
    status: str
    input: dict
    started_at: datetime
    #: attempts started so far, interrupted ones included; the retry limit counts these
    attempts: int = 1
    output: dict | None = None
    #: an approved failure code (`handoff.FAILURE_MESSAGES`), never an exception's text
    failure: str | None = None
    finished_at: datetime | None = None


class ClaimLost(RuntimeError):
    """This process no longer owns the run: another process took it over."""


class WorkflowStore(Protocol):
    """Where workflow runs and their steps are kept."""

    async def create_run(self, run: RunRecord) -> None:
        """Store a new run, owned by its `claimed_by`. (run-1) -> stored ; run-1 again -> error"""

    async def save_step(self, step: StepRecord, *, claimed_by: str) -> bool:
        """Store the step over its earlier record if this token owns the run; False if not.

        (stock done, owner's token) -> True and the run's claim is renewed ;
        (a token that lost the claim) -> False and nothing is written
        """

    async def renew(self, customer_code: str, run_id: str, *, claimed_by: str,
                    now: datetime) -> bool:
        """Show the owner is still working. (owner, 07:05) -> True ; (lost claim) -> False"""

    async def finish_run(self, customer_code: str, run_id: str, *, claimed_by: str,
                         status: str, finished_at: datetime) -> bool:
        """Record how the run ended if this token owns it. (owner, partial) -> True ; else False"""

    async def load(
        self, customer_code: str, run_id: str
    ) -> tuple[RunRecord, dict[str, StepRecord]] | None:
        """The run and its steps by key. (tenant, run-1) -> (run, {stock: ...}) ; else None"""

    async def try_claim(self, customer_code: str, run_id: str, *, claimed_by: str,
                        now: datetime, stale_before: datetime) -> bool:
        """Take over a running run nobody has renewed since `stale_before`, once.

        (run renewed 06:00, stale_before 06:50) -> True, then False for a second process ;
        (run renewed 06:58) -> False ; (finished run) -> False
        """


class InMemoryWorkflowStore:
    """`WorkflowStore` in a dict, for tests and for runs that need no keeping."""

    def __init__(self) -> None:
        self._runs: dict[tuple[str, str], RunRecord] = {}
        self._steps: dict[tuple[str, str], dict[str, StepRecord]] = {}

    def _owns(self, customer_code: str, run_id: str, claimed_by: str) -> bool:
        run = self._runs.get((customer_code, run_id))
        return run is not None and run.status == RUNNING and run.claimed_by == claimed_by

    async def create_run(self, run: RunRecord) -> None:
        key = (run.customer_code, run.run_id)
        if key in self._runs:
            raise ValueError(f"run {run.run_id!r} exists")
        self._runs[key] = run
        self._steps[key] = {}

    async def save_step(self, step: StepRecord, *, claimed_by: str) -> bool:
        if not self._owns(step.customer_code, step.run_id, claimed_by):
            return False
        key = (step.customer_code, step.run_id)
        self._steps[key][step.key] = step
        self._runs[key] = replace(self._runs[key], claimed_at=step.finished_at or step.started_at)
        return True

    async def renew(self, customer_code: str, run_id: str, *, claimed_by: str,
                    now: datetime) -> bool:
        if not self._owns(customer_code, run_id, claimed_by):
            return False
        self._runs[(customer_code, run_id)] = replace(self._runs[(customer_code, run_id)],
                                                      claimed_at=now)
        return True

    async def finish_run(self, customer_code: str, run_id: str, *, claimed_by: str,
                         status: str, finished_at: datetime) -> bool:
        if not self._owns(customer_code, run_id, claimed_by):
            return False
        key = (customer_code, run_id)
        self._runs[key] = replace(self._runs[key], status=status, finished_at=finished_at)
        return True

    async def load(
        self, customer_code: str, run_id: str
    ) -> tuple[RunRecord, dict[str, StepRecord]] | None:
        key = (customer_code, run_id)
        if key not in self._runs:
            return None
        return self._runs[key], dict(self._steps[key])

    async def try_claim(self, customer_code: str, run_id: str, *, claimed_by: str,
                        now: datetime, stale_before: datetime) -> bool:
        run = self._runs.get((customer_code, run_id))
        if run is None or run.status != RUNNING or run.claimed_at >= stale_before:
            return False
        self._runs[(customer_code, run_id)] = replace(run, claimed_at=now, claimed_by=claimed_by)
        return True


class WorkflowRows(Protocol):
    """Workflow state as plain rows: the fields of `RunRecord` and `StepRecord` as dicts."""

    async def create_run(self, run: Mapping) -> None: ...

    async def save_step(self, step: Mapping, *, claimed_by: str) -> bool: ...

    async def renew(self, customer_code: str, run_id: str, *, claimed_by: str,
                    now: datetime) -> bool: ...

    async def finish_run(self, customer_code: str, run_id: str, *, claimed_by: str,
                         status: str, finished_at: datetime) -> bool: ...

    async def load(self, customer_code: str, run_id: str) -> tuple[dict, list[dict]] | None: ...

    async def try_claim(self, customer_code: str, run_id: str, *, claimed_by: str,
                        now: datetime, stale_before: datetime) -> bool: ...


class RowWorkflowStore:
    """`WorkflowStore` over a store of plain rows, turning rows into records and back."""

    def __init__(self, rows: WorkflowRows):
        self._rows = rows

    async def create_run(self, run: RunRecord) -> None:
        await self._rows.create_run(asdict(run))

    async def save_step(self, step: StepRecord, *, claimed_by: str) -> bool:
        return await self._rows.save_step(asdict(step), claimed_by=claimed_by)

    async def renew(self, customer_code: str, run_id: str, *, claimed_by: str,
                    now: datetime) -> bool:
        return await self._rows.renew(customer_code, run_id, claimed_by=claimed_by, now=now)

    async def finish_run(self, customer_code: str, run_id: str, *, claimed_by: str,
                         status: str, finished_at: datetime) -> bool:
        return await self._rows.finish_run(customer_code, run_id, claimed_by=claimed_by,
                                           status=status, finished_at=finished_at)

    async def load(
        self, customer_code: str, run_id: str
    ) -> tuple[RunRecord, dict[str, StepRecord]] | None:
        loaded = await self._rows.load(customer_code, run_id)
        if loaded is None:
            return None
        run, steps = loaded
        return RunRecord(**run), {step["key"]: StepRecord(**step) for step in steps}

    async def try_claim(self, customer_code: str, run_id: str, *, claimed_by: str,
                        now: datetime, stale_before: datetime) -> bool:
        return await self._rows.try_claim(customer_code, run_id, claimed_by=claimed_by,
                                          now=now, stale_before=stale_before)
