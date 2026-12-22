"""The orchestrator: runs a workflow plan's stages, records every step, resumes a stopped run.

Deterministic code, no supervising model (plan C5). For each stage it runs the steps at the same
time, tries a failed step once more (its own retry limit, C7), and hands the typed results on to
the next stage together with the list of steps that are missing and why. A run whose steps all
worked ends `done`; one that went on without a step ends `partial`, and its report can name the
missing section instead of reading silence as "nothing happened"; one that had nothing left to
hand on ends `failed`.

Every step is stored as it starts and as it ends (`workflow_state`). After a crash, `resume`
reuses the finished steps and runs only the rest. A step never writes (`workflow.check_plan`),
so running an unfinished step again can repeat a read, never a change.

The agents themselves run behind `StepRunner`: the orchestrator decides what runs and when; the
runner (the shared `GroundedAgent` runtime, chunk J) decides how, with its own access checks at
each agent call and tool call. Resume asks `may_resume` first (plan C2: access is checked again
on resume), because the finished steps it reuses were read under the scope of their own time;
a run that may not go on is ended `failed` and nothing is handed on.
"""

from __future__ import annotations

import asyncio
import uuid
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable, Mapping, Protocol

from app.agent.orchestration.agents import AgentSpec
from app.agent.orchestration.workflow import PlanError, StepPlan, WorkflowPlan, check_plan
from app.agent.orchestration.workflow_state import (
    DONE,
    FAILED,
    PARTIAL,
    RUNNING,
    RunRecord,
    StepRecord,
    WorkflowStore,
)

#: how many times a failed step is tried again before the run goes on without it
READ_RETRIES = 1
#: a running run nobody has touched for this long is taken to be stopped, and may be resumed
CLAIM_LEASE = timedelta(minutes=10)
#: the longest failure reason kept, so an error's message cannot fill the table
REASON_LIMIT = 200
NOT_RUN = "not run: the stage before it had nothing to hand on"
ACCESS_WITHDRAWN = "not run: access to the run was withdrawn"


class StepRunner(Protocol):
    """Runs one declared agent on what it is given and returns its typed result."""

    async def run(self, agent: AgentSpec, given: Any, *, customer_code: str, run_id: str) -> Any:
        """The agent's result. (stock worker, Week 21 Dec) -> Section ; a failure raises"""


@dataclass(frozen=True, slots=True)
class StepOutcome:
    key: str
    agent: str
    #: done or failed
    status: str
    output: Any = None
    reason: str | None = None
    attempts: int = 0
    #: the result came from the stored state of an earlier attempt at the run
    was_reused: bool = False

    @property
    def is_done(self) -> bool:
        return self.status == DONE


@dataclass(frozen=True, slots=True)
class Handoff:
    """What a later stage is given: the results that exist and the steps that are missing."""

    outputs: tuple[Any, ...]
    received: tuple[str, ...]
    missing: tuple[tuple[str, str], ...]

    @classmethod
    def of(cls, outcomes: tuple[StepOutcome, ...]) -> "Handoff":
        done = [o for o in outcomes if o.is_done]
        return cls(
            outputs=tuple(o.output for o in done),
            received=tuple(o.key for o in done),
            missing=tuple((o.key, o.reason or "") for o in outcomes if not o.is_done),
        )

    def to_record(self) -> dict:
        return {"received": list(self.received),
                "missing": [{"step": key, "reason": reason} for key, reason in self.missing]}


@dataclass(frozen=True, slots=True)
class WorkflowResult:
    run_id: str
    #: done, partial or failed
    status: str
    outcomes: Mapping[str, StepOutcome]
    #: the final step's result when the last stage is one step that worked; otherwise None
    output: Any
    #: every step without a result, in plan order, with the reason
    missing: tuple[tuple[str, str], ...]


class Orchestrator:
    """Runs and resumes workflows over the declared agents."""

    def __init__(
        self,
        agents: Mapping[str, AgentSpec],
        runner: StepRunner,
        store: WorkflowStore,
        *,
        may_resume: Callable[[RunRecord], Awaitable[bool]],
        clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
        read_retries: int = READ_RETRIES,
        lease: timedelta = CLAIM_LEASE,
    ):
        self._agents = agents
        self._runner = runner
        self._store = store
        self._may_resume = may_resume
        self._clock = clock
        self._read_retries = read_retries
        self._lease = lease

    def check(self, plan: WorkflowPlan) -> None:
        """Nothing when the plan can run over these agents; otherwise a `PlanError`."""
        check_plan(plan, self._agents)

    async def start(
        self,
        plan: WorkflowPlan,
        given: Any,
        *,
        customer_code: str,
        parent_run_id: str | None = None,
        run_id: str | None = None,
    ) -> WorkflowResult:
        """Run the workflow from its first stage and return how it ended.

        (weekly review, Week 21 Dec) -> done with Review's brief ; one worker down -> partial,
        missing names it
        """
        # Step 1: Check the plan and the input before storing anything, so that a wrong
        # workflow leaves no half-made run behind.
        self.check(plan)
        if not isinstance(given, plan.input_type):
            raise PlanError(f"workflow {plan.name!r} takes {plan.input_type.__name__}, "
                            f"not {type(given).__name__}")
        # Step 2: Store the run, claimed by this process, so another process can see it and
        # resume it if this one stops.
        now = self._clock()
        run = RunRecord(run_id=run_id or uuid.uuid4().hex, customer_code=customer_code,
                        workflow=plan.name, input=given.to_record(), status=RUNNING,
                        started_at=now, claimed_at=now, parent_run_id=parent_run_id)
        await self._store.create_run(run)
        return await self._carry_on(plan, run, given, finished={})

    async def resume(
        self, plan: WorkflowPlan, *, customer_code: str, run_id: str
    ) -> WorkflowResult | None:
        """Finish a stopped run, reusing its finished steps; None when there is nothing to do.

        (run stopped in Review) -> Review runs, the workers are reused ; (finished run) -> its
        stored result ; (run another process is working on, or unknown run) -> None ;
        (access withdrawn since it stopped) -> failed, nothing run or handed on
        """
        # Step 1: Find the run in this tenant only, so a run id cannot reach another tenant.
        self.check(plan)
        loaded = await self._store.load(customer_code, run_id)
        if loaded is None:
            return None
        run, steps = loaded
        if run.workflow != plan.name:
            raise PlanError(f"run {run_id!r} is a {run.workflow!r} run, not {plan.name!r}")
        finished = {key: self._outcome_of(step) for key, step in steps.items()
                    if step.status == DONE}
        # Step 2: Give back a run that has ended as it was stored, because running it again
        # would repeat its reads for nothing.
        if run.status != RUNNING:
            failed = {key: self._outcome_of(step) for key, step in steps.items()
                      if step.status == FAILED}
            return self._result(plan, run.run_id, run.status, {**failed, **finished})
        # Step 3: Claim it only when nobody has touched it for the lease, otherwise two
        # processes would run the same steps side by side.
        now = self._clock()
        if not await self._store.try_claim(customer_code, run_id, now=now,
                                           stale_before=now - self._lease):
            return None
        # Step 4: Check access again before anything is reused or run, because the stored
        # results were read under the scope the run had before it stopped.
        if not await self._may_resume(run):
            await self._store.finish_run(customer_code, run_id, FAILED, self._clock())
            return self._result(plan, run.run_id, FAILED, finished, absent=ACCESS_WITHDRAWN)
        given = plan.input_type.from_record(run.input)
        return await self._carry_on(plan, run, given, finished=finished)

    async def _carry_on(
        self, plan: WorkflowPlan, run: RunRecord, given: Any, *, finished: dict[str, StepOutcome]
    ) -> WorkflowResult:
        """Run every stage from the first, reusing finished steps, and store how the run ended."""
        outcomes: dict[str, StepOutcome] = {}
        for index, stage in enumerate(plan.stages):
            # Step 1: Hand a later stage what the stage before it produced; stop when that is
            # nothing, because its agents would have nothing to work from.
            if index:
                handoff = Handoff.of(tuple(outcomes[step.key] for step in plan.stages[index - 1]))
                if not handoff.outputs:
                    break
                stage_input, input_record = handoff, handoff.to_record()
            else:
                stage_input, input_record = given, given.to_record()
            # Step 2: Run the stage's steps at the same time.
            results = await asyncio.gather(*(
                self._run_step(run, index, step, stage_input, input_record, finished)
                for step in stage))
            outcomes.update((outcome.key, outcome) for outcome in results)
        # Step 3: Store the ending: done when every step worked, failed when the last stage
        # produced nothing, otherwise partial.
        last = [outcomes.get(step.key) for step in plan.stages[-1]]
        if all(o is not None and o.is_done for o in outcomes.values()) and None not in last:
            status = DONE
        elif not any(o is not None and o.is_done for o in last):
            status = FAILED
        else:
            status = PARTIAL
        await self._store.finish_run(run.customer_code, run.run_id, status, self._clock())
        return self._result(plan, run.run_id, status, outcomes)

    async def _run_step(
        self,
        run: RunRecord,
        stage: int,
        step: StepPlan,
        given: Any,
        input_record: dict,
        finished: dict[str, StepOutcome],
    ) -> StepOutcome:
        """The step's outcome: reused when it finished before, else run with one more try."""
        if step.key in finished:
            return finished[step.key]
        agent = self._agents[step.agent]
        started = self._clock()
        record = StepRecord(run_id=run.run_id, customer_code=run.customer_code, key=step.key,
                            stage=stage, agent=agent.name, status=RUNNING, input=input_record,
                            started_at=started)
        reason = ""
        for attempt in range(1, self._read_retries + 2):
            # Step 1: Record the attempt before it runs, so that a crash leaves the step
            # visibly unfinished and resume runs it again.
            await self._store.save_step(_with(record, attempts=attempt))
            try:
                output = await self._runner.run(agent, given, customer_code=run.customer_code,
                                                run_id=run.run_id)
            except Exception as error:  # a cancelled task (process stopping) is not caught
                reason = f"{type(error).__name__}: {error}"[:REASON_LIMIT]
                continue
            # Step 2: Accept only the declared type, otherwise the next stage would be handed
            # a value it was never written for.
            if not isinstance(output, agent.output_type):
                reason = (f"returned {type(output).__name__}, "
                          f"declared {agent.output_type.__name__}")
                continue
            await self._store.save_step(_with(record, attempts=attempt, status=DONE,
                                              output=output.to_record(),
                                              finished_at=self._clock()))
            return StepOutcome(step.key, agent.name, DONE, output=output, attempts=attempt)
        # Step 3: Record the failure with its reason and let the run go on without it.
        attempts = self._read_retries + 1
        await self._store.save_step(_with(record, attempts=attempts, status=FAILED,
                                          reason=reason, finished_at=self._clock()))
        return StepOutcome(step.key, agent.name, FAILED, reason=reason, attempts=attempts)

    def _outcome_of(self, step: StepRecord) -> StepOutcome:
        """A stored step as an outcome, its result rebuilt as the agent's declared type."""
        output = None
        if step.status == DONE and step.output is not None:
            output = self._agents[step.agent].output_type.from_record(step.output)
        return StepOutcome(step.key, step.agent, step.status, output=output, reason=step.reason,
                           attempts=step.attempts, was_reused=True)

    @staticmethod
    def _result(
        plan: WorkflowPlan,
        run_id: str,
        status: str,
        outcomes: Mapping[str, StepOutcome],
        *,
        absent: str = NOT_RUN,
    ) -> WorkflowResult:
        """The run's result: the final step's output and every missing step with its reason."""
        missing = tuple(
            (step.key, _reason(outcomes.get(step.key), absent))
            for stage in plan.stages for step in stage
            if step.key not in outcomes or not outcomes[step.key].is_done)
        last = plan.stages[-1]
        # a run stopped for withdrawn access hands nothing on, not even a final result it had
        final = outcomes.get(last[0].key) if len(last) == 1 else None
        output = final.output if final is not None and final.is_done and absent == NOT_RUN else None
        return WorkflowResult(run_id, status, dict(outcomes), output, missing)


def _with(record: StepRecord, **changes: Any) -> StepRecord:
    return replace(record, **changes)


def _reason(outcome: StepOutcome | None, absent: str) -> str:
    """Why a step has no result: its failure, or why it never ran."""
    return absent if outcome is None else outcome.reason or ""
