"""The orchestrator: runs a workflow plan's stages, records every step, resumes a stopped run.

Deterministic code, no supervising model (plan C5). For each stage it runs the steps at the same
time, tries a failed step once more (its own retry limit, C7), and hands the next stage a typed
`Handoff`: the results that exist and the steps that are missing, each with an approved failure
code. A run whose steps all worked ends `done`; one that went on without a step ends `partial`,
so its report can name the missing section instead of reading silence as "nothing happened";
one that had nothing left to hand on ends `failed`.

State and ownership (`workflow_state`):

- Every attempt is stored as it starts and as it ends, so a crash leaves it visibly unfinished.
- The process running a run owns it by a claim token and renews the claim while a stage runs;
  every write names the token, and a process that lost the claim stops (`ClaimLost`) instead
  of overwriting the new owner's work.
- The retry limit counts stored attempts, so a restart never gives a step a fresh budget, and a
  step that failed stays failed.

Resume checks access first (`may_resume`, plan C2), before it returns or reuses anything: the
stored results were read under the scope the run had when they were made. It then checks the
run was started under this very version of the workflow (`workflow.plan_version`), so a report
never mixes sections made under old rules with steps run under new ones. A refused resume
returns no step data at all.

When a stage stops early (the process is stopping, or the claim was lost), every one of its
workers is cancelled and waited for before the stage exits, so no worker can save a result
after the run has let go of it.

A step never writes (`workflow.check_plan`), so running an unfinished step again repeats a read,
never a change. The agents run behind `StepRunner` (the `GroundedAgent` runtime, chunk J), which
checks access at each agent call and tool call.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable, Mapping, Protocol

from app.agent.orchestration.agents import AgentSpec
from app.agent.orchestration.handoff import Handoff, Missing, type_name
from app.agent.orchestration.workflow import (
    PlanError,
    StepPlan,
    WorkflowPlan,
    check_plan,
    plan_version,
)
from app.agent.orchestration.workflow_state import (
    DONE,
    FAILED,
    PARTIAL,
    RUNNING,
    ClaimLost,
    RunRecord,
    StepRecord,
    WorkflowStore,
)

logger = logging.getLogger(__name__)

#: how many times a failed step is tried again, across restarts, before the run goes on
READ_RETRIES = 1
#: a running run whose claim nobody renewed for this long is taken to be stopped
CLAIM_LEASE = timedelta(minutes=10)


class RetryWithProgress(Exception):
    """A step asks for its retry and hands over what it already checked, so the next attempt
    (a restart included) re-reads only what failed. The orchestrator stores the progress on the
    running step and gives it back; the retry budget stays the orchestrator's (C5, C7)."""

    def __init__(self, progress: dict):
        super().__init__("the step asks for its retry")
        self.progress = progress


class StepRunner(Protocol):
    """Runs one declared agent on what it is given and returns its typed result."""

    async def run(self, agent: AgentSpec, given: Any, *, customer_code: str, run_id: str,
                  is_last_attempt: bool = True, progress: dict | None = None) -> Any:
        """The agent's result. (stock worker, Week 21 Dec) -> Section ; a failure raises.
        `is_last_attempt` says no retry follows, from the stored attempt count, so a step can
        keep what it read instead of failing; `progress` is what an earlier attempt checked
        and handed over (`RetryWithProgress`) (weekly review, reviews of step J part 2)."""


@dataclass(frozen=True, slots=True)
class StepOutcome:
    key: str
    agent: str
    #: done or failed
    status: str
    output: Any = None
    #: an approved failure code when the step failed (`handoff.FAILURE_MESSAGES`)
    failure: str | None = None
    attempts: int = 0
    #: the outcome came from the stored state of an earlier process
    was_reused: bool = False

    @property
    def is_done(self) -> bool:
        return self.status == DONE


@dataclass(frozen=True, slots=True)
class WorkflowResult:
    run_id: str
    #: done, partial or failed
    status: str
    outcomes: Mapping[str, StepOutcome]
    #: the final step's result when the last stage is one step that worked; otherwise None
    output: Any
    #: every step without a result, in plan order
    missing: tuple[Missing, ...]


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
        renew_every_seconds: float | None = None,
    ):
        self._agents = agents
        self._runner = runner
        self._store = store
        self._may_resume = may_resume
        self._clock = clock
        self._attempt_limit = read_retries + 1
        self._lease = lease
        # renew well inside the lease, so a healthy slow step never looks abandoned
        self._renew_every = (renew_every_seconds if renew_every_seconds is not None
                             else lease.total_seconds() / 3)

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
        missing names it ; (another process took the run over) -> raises ClaimLost
        """
        # Step 1: Check the plan and the input before storing anything, so that a wrong
        # workflow leaves no half-made run behind.
        self.check(plan)
        if not isinstance(given, plan.input_type):
            raise PlanError(f"workflow {plan.name!r} takes {plan.input_type.__name__}, "
                            f"not {type(given).__name__}")
        # Step 2: Store the run owned by a fresh claim token, so another process can see it,
        # and take it over only if this one stops renewing.
        now, token = self._clock(), uuid.uuid4().hex
        run = RunRecord(run_id=run_id or uuid.uuid4().hex, customer_code=customer_code,
                        workflow=plan.name, workflow_version=plan_version(plan, self._agents),
                        input=given.to_record(), status=RUNNING,
                        started_at=now, claimed_at=now, claimed_by=token,
                        parent_run_id=parent_run_id)
        await self._store.create_run(run)
        return await self._carry_on(plan, run, token, given, ended={}, attempts_used={})

    async def resume(
        self, plan: WorkflowPlan, *, customer_code: str, run_id: str
    ) -> WorkflowResult | None:
        """Finish a stopped run from its stored state; None when there is nothing to do.

        (run stopped in Review) -> Review runs, the workers are reused ; (ended run) -> its
        stored result ; (access withdrawn) -> failed with no step data ; (run another process
        is renewing, or unknown run) -> None
        """
        # Step 1: Find the run in this tenant only, so a run id cannot reach another tenant.
        self.check(plan)
        loaded = await self._store.load(customer_code, run_id)
        if loaded is None:
            return None
        run, steps = loaded
        if run.workflow != plan.name:
            raise PlanError(f"run {run_id!r} is a {run.workflow!r} run, not {plan.name!r}")
        token = uuid.uuid4().hex
        # Step 2: Check access before returning or reusing anything, because every stored
        # result was read under the scope the run had when it was made.
        if not await self._may_resume(run):
            if run.status == RUNNING:
                await self._end_refused_run(run, token)
            return self._refused(plan, run_id, "access_withdrawn")
        # Step 2b: Decline a run started under another version of the workflow, because its
        # stored sections were made under rules the steps here do not follow. Leave the run as
        # it is: during a rolling deploy or a rollback, a process on the run's own version can
        # still finish it; the scheduler closes it only once that version is gone (chunk L).
        if run.workflow_version != plan_version(plan, self._agents):
            return self._refused(plan, run_id, "workflow_changed")
        # Step 3: Give back a run that has ended as it was stored, because running it again
        # would repeat its reads for nothing.
        if run.status != RUNNING:
            return self._result(plan, run_id, run.status, self._ended(steps))
        # Step 4: Take the run over only when nobody renewed it for the lease, then read its
        # state again, because the previous owner may have saved a step in between.
        now = self._clock()
        if not await self._store.try_claim(customer_code, run_id, claimed_by=token, now=now,
                                           stale_before=now - self._lease):
            return None
        reloaded = await self._store.load(customer_code, run_id)
        if reloaded is None:
            return None
        run, steps = reloaded
        attempts_used = {key: step.attempts for key, step in steps.items()
                         if step.status == RUNNING}
        # what an unfinished step already checked, handed back to its next attempt
        progress = {key: step.output for key, step in steps.items()
                    if step.status == RUNNING and step.output}
        given = plan.input_type.from_record(run.input)
        return await self._carry_on(plan, run, token, given, ended=self._ended(steps),
                                    attempts_used=attempts_used, progress=progress)

    async def _carry_on(
        self,
        plan: WorkflowPlan,
        run: RunRecord,
        token: str,
        given: Any,
        *,
        ended: dict[str, StepOutcome],
        attempts_used: dict[str, int],
        progress: dict[str, dict] | None = None,
    ) -> WorkflowResult:
        """Run every stage from the first, reusing ended steps, and store how the run ended."""
        outcomes: dict[str, StepOutcome] = {}
        for index, stage in enumerate(plan.stages):
            # Step 1: Hand a later stage the typed results of the stage before; stop when there
            # are none, because its agents would have nothing to work from.
            if index:
                before = plan.stages[index - 1]
                item_type = self._agents[before[0].agent].output_type
                stage_input = _handoff(item_type, tuple(outcomes[s.key] for s in before))
                if not stage_input.outputs:
                    break
            else:
                stage_input = given
            # Step 2: Run the stage's steps at the same time while the claim is kept renewed.
            results = await self._run_stage(run, token, [
                self._run_step(run, token, index, step, stage_input, ended,
                               attempts_used.get(step.key, 0),
                               (progress or {}).get(step.key))
                for step in stage])
            outcomes.update((outcome.key, outcome) for outcome in results)
        # Step 3: Store the ending, only while still the owner: done when every step worked,
        # failed when the last stage produced nothing, otherwise partial.
        last = [outcomes.get(step.key) for step in plan.stages[-1]]
        # a step that ran but reports its own section failed (`is_failed`) makes the run partial,
        # so a report never reads as complete while a section could not be checked
        reports_failure = any(getattr(o.output, "is_failed", False) is True
                              for o in outcomes.values() if o is not None and o.is_done)
        if None not in last and all(o.is_done for o in outcomes.values()) and not reports_failure:
            status = DONE
        elif not any(o is not None and o.is_done for o in last):
            status = FAILED
        else:
            status = PARTIAL
        if not await self._store.finish_run(run.customer_code, run.run_id, claimed_by=token,
                                            status=status, finished_at=self._clock()):
            raise ClaimLost(run.run_id)
        return self._result(plan, run.run_id, status, outcomes)

    async def _run_stage(self, run: RunRecord, token: str, steps: list) -> list[StepOutcome]:
        """The stage's outcomes, in step order; the first worker to stop the stage wins.

        (three workers done) -> their outcomes ; (one cancelled, or the claim lost) -> the
        others are cancelled and waited for, then the cancellation or `ClaimLost` is raised
        """
        workers = [asyncio.ensure_future(step) for step in steps]
        keeper = asyncio.ensure_future(self._keep_claim(run, token))
        try:
            # Step 1: Wait until every worker ends, or until one stops the stage (a crash) or
            # the keeper reports the claim lost.
            pending = set(workers)
            while pending:
                done, pending = await asyncio.wait(
                    pending | {keeper}, return_when=asyncio.FIRST_COMPLETED)
                pending.discard(keeper)
                if keeper.done():
                    keeper.result()  # raises ClaimLost
                for task in done:
                    if task is not keeper and (task.cancelled() or task.exception()):
                        task.result()  # raises the worker's cancellation or error
            return [worker.result() for worker in workers]
        finally:
            # Step 2: Stop every worker still running and wait for all of them, otherwise one
            # could save a result after the run let go of its claim.
            await _stop_and_wait([*workers, keeper])

    async def _keep_claim(self, run: RunRecord, token: str) -> None:
        """Renew the claim on a timer until cancelled; raise `ClaimLost` once it is refused."""
        while True:
            await asyncio.sleep(self._renew_every)
            if not await self._store.renew(run.customer_code, run.run_id, claimed_by=token,
                                           now=self._clock()):
                raise ClaimLost(run.run_id)

    async def _run_step(
        self,
        run: RunRecord,
        token: str,
        stage: int,
        step: StepPlan,
        given: Any,
        ended: dict[str, StepOutcome],
        used: int,
        progress: dict | None = None,
    ) -> StepOutcome:
        """The step's outcome: reused when it ended before, else run within its attempt limit."""
        if step.key in ended:
            return ended[step.key]
        agent = self._agents[step.agent]
        record = StepRecord(run_id=run.run_id, customer_code=run.customer_code, key=step.key,
                            stage=stage, agent=agent.name, status=RUNNING,
                            input=given.to_record(), started_at=self._clock(), attempts=used,
                            output=progress)
        failure = "interrupted"
        # Step 1: Go on from the stored attempt count, because a restart must not give a
        # step a fresh retry budget; an interrupted attempt counts as used.
        for attempt in range(used + 1, self._attempt_limit + 1):
            # Step 2: Record the attempt before it runs, so that a crash leaves it visibly
            # unfinished and counted.
            record = replace(record, attempts=attempt)
            await self._save(record, token)
            try:
                output = await self._runner.run(
                    agent, given, customer_code=run.customer_code, run_id=run.run_id,
                    is_last_attempt=attempt >= self._attempt_limit, progress=progress)
            except RetryWithProgress as more:
                # Step 2b: Store what the attempt checked before the next one, so a restart
                # hands it back instead of reading it again.
                progress = more.progress
                record = replace(record, output=progress)
                await self._save(record, token)
                failure = "timeout"
                continue
            except TimeoutError:
                failure = "timeout"
                continue
            except Exception:  # a cancelled task (process stopping) is not caught
                failure = "error"
                # the error's text stays in the server log, never in the state or a report
                logger.warning("workflow.step_failed run=%s step=%s attempt=%s",
                               run.run_id, step.key, attempt, exc_info=True)
                continue
            # Step 3: Accept only the declared type, otherwise the next stage would be handed
            # a value it was never written for.
            if isinstance(output, agent.output_type):
                await self._save(replace(record, status=DONE, output=output.to_record(),
                                         finished_at=self._clock()), token)
                return StepOutcome(step.key, agent.name, DONE, output=output, attempts=attempt)
            failure = "wrong_result"
            logger.warning("workflow.step_wrong_result run=%s step=%s returned=%s want=%s",
                           run.run_id, step.key, type(output).__name__,
                           type_name(agent.output_type))
        # Step 4: A step that saved progress before its attempts ran out (a crash during the last
        # one included) ends from that progress when its runner can finalize it, reading
        # nothing again, so checked figures are never dropped (seventh review of step J).
        finalize = getattr(self._runner, "finalize", None)
        if progress and finalize is not None:
            try:
                output = await finalize(agent, given, progress=progress, failure=failure)
            except Exception:  # an ordinary error fails the step; a cancellation propagates
                output = None
                logger.warning("workflow.finalize_failed run=%s step=%s", run.run_id, step.key,
                               exc_info=True)
            if isinstance(output, agent.output_type):
                await self._save(replace(record, status=DONE, output=output.to_record(),
                                         finished_at=self._clock()), token)
                return StepOutcome(step.key, agent.name, DONE, output=output,
                                   attempts=record.attempts)
        # Step 5: Record the failure with its code and let the run go on without the step.
        await self._save(replace(record, status=FAILED, failure=failure,
                                 finished_at=self._clock()), token)
        return StepOutcome(step.key, agent.name, FAILED, failure=failure,
                           attempts=record.attempts)

    async def _save(self, step: StepRecord, token: str) -> None:
        """Store the step while still the owner; otherwise stop with `ClaimLost`."""
        if not await self._store.save_step(step, claimed_by=token):
            raise ClaimLost(step.run_id)

    async def _end_refused_run(self, run: RunRecord, token: str) -> None:
        """End a running run whose access was withdrawn, if no live process still owns it."""
        now = self._clock()
        if await self._store.try_claim(run.customer_code, run.run_id, claimed_by=token,
                                       now=now, stale_before=now - self._lease):
            await self._store.finish_run(run.customer_code, run.run_id, claimed_by=token,
                                         status=FAILED, finished_at=now)

    def _ended(self, steps: Mapping[str, StepRecord]) -> dict[str, StepOutcome]:
        """The stored steps that ended, done or failed, as outcomes to reuse."""
        return {key: self._outcome_of(step) for key, step in steps.items()
                if step.status in (DONE, FAILED)}

    def _outcome_of(self, step: StepRecord) -> StepOutcome:
        """A stored step as an outcome, its result rebuilt as the agent's declared type."""
        output = None
        if step.status == DONE and step.output is not None:
            output = self._agents[step.agent].output_type.from_record(step.output)
        return StepOutcome(step.key, step.agent, step.status, output=output,
                           failure=step.failure, attempts=step.attempts, was_reused=True)

    @staticmethod
    def _refused(plan: WorkflowPlan, run_id: str, failure: str) -> WorkflowResult:
        """A refused resume: failed, with no step's data, every step missing for that reason."""
        missing = tuple(Missing(step.key, failure) for stage in plan.stages for step in stage)
        return WorkflowResult(run_id, FAILED, {}, None, missing)

    @staticmethod
    def _result(
        plan: WorkflowPlan, run_id: str, status: str, outcomes: Mapping[str, StepOutcome]
    ) -> WorkflowResult:
        """The run's result: the final step's output and every missing step."""
        missing = tuple(
            Missing(step.key, (outcomes[step.key].failure or "error")
                    if step.key in outcomes else "not_run")
            for stage in plan.stages for step in stage
            if step.key not in outcomes or not outcomes[step.key].is_done)
        last = plan.stages[-1]
        final = outcomes.get(last[0].key) if len(last) == 1 else None
        output = final.output if final is not None and final.is_done else None
        return WorkflowResult(run_id, status, dict(outcomes), output, missing)


def _handoff(item_type: type, outcomes: tuple[StepOutcome, ...]) -> Handoff:
    """What the next stage is given from these outcomes: results, and the missing steps."""
    done = [o for o in outcomes if o.is_done]
    return Handoff(
        item_type=item_type,
        outputs=tuple(o.output for o in done),
        received=tuple(o.key for o in done),
        missing=tuple(Missing(o.key, o.failure or "error") for o in outcomes if not o.is_done),
    )


async def _stop_and_wait(tasks: list[asyncio.Task]) -> None:
    """Cancel these tasks and wait until every one has stopped, even if cancelled meanwhile.

    (workers cleaning up for 0.1 s, the stage cancelled again) -> returns after they stopped,
    then raises that cancellation ; (nothing cancels the stage) -> returns once they stopped
    """
    for task in tasks:
        task.cancel()
    was_cancelled = False
    pending = [task for task in tasks if not task.done()]
    # Step 1: Keep waiting through repeated cancellations, because a worker still cleaning up
    # could otherwise save a result after the stage has returned.
    while pending:
        try:
            await asyncio.wait(pending)
        except asyncio.CancelledError:
            was_cancelled = True
        pending = [task for task in tasks if not task.done()]
    # Step 2: Pass a cancellation that arrived while waiting on, now that nothing runs.
    if was_cancelled:
        raise asyncio.CancelledError()
