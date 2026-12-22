"""Workflow state: one record per run and one per step, kept so a stopped run can be resumed.

The orchestrator writes a step's record when the step starts and again when it ends, with the
typed result as plain data (`Recordable.to_record`). On resume the finished steps are read back
and reused; only the others run again.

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
    input: dict
    status: str
    started_at: datetime
    #: when a process last showed it is working on the run; resume takes over a stale claim
    claimed_at: datetime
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
    attempts: int = 1
    output: dict | None = None
    #: why the step failed; the error's kind and message, never question or answer text
    reason: str | None = None
    finished_at: datetime | None = None


class WorkflowStore(Protocol):
    """Where workflow runs and their steps are kept."""

    async def create_run(self, run: RunRecord) -> None:
        """Store a new run. (RunRecord run-1) -> stored ; the same run id again -> error"""

    async def save_step(self, step: StepRecord) -> None:
        """Store the step, replacing its earlier record, and mark the run as being worked on.

        (stock running, attempt 1) then (stock done) -> one record for stock, done
        """

    async def finish_run(
        self, customer_code: str, run_id: str, status: str, finished_at: datetime
    ) -> None:
        """Record how the run ended. (tenant, run-1, partial, 07:04) -> run-1 partial"""

    async def load(
        self, customer_code: str, run_id: str
    ) -> tuple[RunRecord, dict[str, StepRecord]] | None:
        """The run and its steps by key. (tenant, run-1) -> (run, {stock: ...}) ; else None"""

    async def try_claim(
        self, customer_code: str, run_id: str, *, now: datetime, stale_before: datetime
    ) -> bool:
        """Take over a running run nobody has touched since `stale_before`, once.

        (run last touched 06:00, stale_before 06:50) -> True, then False for a second process ;
        (run touched 06:58) -> False ; (finished run) -> False
        """


class InMemoryWorkflowStore:
    """`WorkflowStore` in a dict, for tests and for runs that need no keeping."""

    def __init__(self) -> None:
        self._runs: dict[tuple[str, str], RunRecord] = {}
        self._steps: dict[tuple[str, str], dict[str, StepRecord]] = {}

    async def create_run(self, run: RunRecord) -> None:
        key = (run.customer_code, run.run_id)
        if key in self._runs:
            raise ValueError(f"run {run.run_id!r} exists")
        self._runs[key] = run
        self._steps[key] = {}

    async def save_step(self, step: StepRecord) -> None:
        key = (step.customer_code, step.run_id)
        self._steps[key][step.key] = step
        self._runs[key] = replace(self._runs[key], claimed_at=step.finished_at or step.started_at)

    async def finish_run(
        self, customer_code: str, run_id: str, status: str, finished_at: datetime
    ) -> None:
        key = (customer_code, run_id)
        self._runs[key] = replace(self._runs[key], status=status, finished_at=finished_at)

    async def load(
        self, customer_code: str, run_id: str
    ) -> tuple[RunRecord, dict[str, StepRecord]] | None:
        key = (customer_code, run_id)
        if key not in self._runs:
            return None
        return self._runs[key], dict(self._steps[key])

    async def try_claim(
        self, customer_code: str, run_id: str, *, now: datetime, stale_before: datetime
    ) -> bool:
        run = self._runs.get((customer_code, run_id))
        if run is None or run.status != RUNNING or run.claimed_at >= stale_before:
            return False
        self._runs[(customer_code, run_id)] = replace(run, claimed_at=now)
        return True


class WorkflowRows(Protocol):
    """Workflow state as plain rows: the fields of `RunRecord` and `StepRecord` as dicts."""

    async def create_run(self, run: Mapping) -> None: ...

    async def save_step(self, step: Mapping) -> None: ...

    async def finish_run(
        self, customer_code: str, run_id: str, status: str, finished_at: datetime
    ) -> None: ...

    async def load(self, customer_code: str, run_id: str) -> tuple[dict, list[dict]] | None: ...

    async def try_claim(
        self, customer_code: str, run_id: str, *, now: datetime, stale_before: datetime
    ) -> bool: ...


class RowWorkflowStore:
    """`WorkflowStore` over a store of plain rows, turning rows into records and back."""

    def __init__(self, rows: WorkflowRows):
        self._rows = rows

    async def create_run(self, run: RunRecord) -> None:
        await self._rows.create_run(asdict(run))

    async def save_step(self, step: StepRecord) -> None:
        await self._rows.save_step(asdict(step))

    async def finish_run(
        self, customer_code: str, run_id: str, status: str, finished_at: datetime
    ) -> None:
        await self._rows.finish_run(customer_code, run_id, status, finished_at)

    async def load(
        self, customer_code: str, run_id: str
    ) -> tuple[RunRecord, dict[str, StepRecord]] | None:
        loaded = await self._rows.load(customer_code, run_id)
        if loaded is None:
            return None
        run, steps = loaded
        return RunRecord(**run), {step["key"]: StepRecord(**step) for step in steps}

    async def try_claim(
        self, customer_code: str, run_id: str, *, now: datetime, stale_before: datetime
    ) -> bool:
        return await self._rows.try_claim(customer_code, run_id, now=now,
                                          stale_before=stale_before)
