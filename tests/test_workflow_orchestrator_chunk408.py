"""Chunk 408 (Gate 2 chunk H): the orchestrator runs a workflow's steps, keeps their state, resumes.

A workflow is stages of steps. The steps of one stage run at the same time; each later stage is
handed the typed results of the stage before it. Every step is recorded as it starts and ends,
so a run that stopped half way is resumed without running its finished steps again. A step that
fails is tried once more; if it still fails the run goes on without it and says what is missing.

The weekly review is the example throughout: Stock, Deliveries and Handhelds read in parallel,
then Review is handed their sections.
"""

import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

import pytest

from app.agent.orchestration.agents import AgentSpec
from app.agent.orchestration.orchestrator import Orchestrator
from app.agent.orchestration.workflow import PlanError, StepPlan, WorkflowPlan
from app.agent.orchestration.workflow_state import InMemoryWorkflowStore

CC = "tenant-408"
NOW = datetime(2026, 12, 28, 7, 0, tzinfo=timezone.utc)


@dataclass(frozen=True)
class Week:
    start: str

    def to_record(self) -> dict:
        return {"start": self.start}

    @classmethod
    def from_record(cls, data: dict) -> "Week":
        return cls(data["start"])


@dataclass(frozen=True)
class Section:
    name: str
    lines: tuple[str, ...]

    def to_record(self) -> dict:
        return {"name": self.name, "lines": list(self.lines)}

    @classmethod
    def from_record(cls, data: dict) -> "Section":
        return cls(data["name"], tuple(data["lines"]))


@dataclass(frozen=True)
class Brief:
    text: str

    def to_record(self) -> dict:
        return {"text": self.text}

    @classmethod
    def from_record(cls, data: dict) -> "Brief":
        return cls(data["text"])


class NotRecordable:
    pass


def _worker(name: str, **over) -> AgentSpec:
    values = dict(name=name, job=f"Read the {name} facts of the week.", profile="analytics",
                  input_type=Week, output_type=Section, read_groups=frozenset({"analytics"}))
    return AgentSpec(**{**values, **over})


REVIEW = AgentSpec(name="review", job="Relate the week's facts.", profile="analytics",
                   input_type=Section, output_type=Brief, minimum_tier="strong")
AGENTS = {spec.name: spec for spec in
          (_worker("stock"), _worker("deliveries"), _worker("handhelds"), REVIEW)}
WEEKLY = WorkflowPlan.of(
    "weekly_review", Week,
    (StepPlan("stock", "stock"), StepPlan("deliveries", "deliveries"),
     StepPlan("handhelds", "handhelds")),
    (StepPlan("review", "review"),),
)


async def still_allowed(run) -> bool:
    return True


class FakeRunner:
    """Runs each agent with a scripted behaviour and records every call."""

    def __init__(self, **behaviours):
        self.behaviours = behaviours
        self.calls: list[str] = []

    async def run(self, agent, given, *, customer_code, run_id):
        self.calls.append(agent.name)
        behaviour = self.behaviours.get(agent.name)
        if behaviour is not None:
            return await behaviour(given)
        if agent.name == "review":
            return Brief(" | ".join(f"{s.name}:{len(s.lines)}" for s in given.outputs))
        return Section(agent.name, (f"{agent.name} line",))


def _orchestrator(runner, store=None, **over) -> Orchestrator:
    return Orchestrator(AGENTS, runner, store or InMemoryWorkflowStore(),
                        clock=lambda: NOW, **{"may_resume": still_allowed, **over})


async def test_parallel_workers_then_review_is_handed_their_sections():
    started: set[str] = set()
    everyone_started = asyncio.Event()

    async def waits_for_the_others(name):
        started.add(name)
        if len(started) == 3:
            everyone_started.set()
        # if the workers ran one after another this would wait for ever
        await asyncio.wait_for(everyone_started.wait(), timeout=1)
        return Section(name, (f"{name} line",))

    runner = FakeRunner(**{name: (lambda given, n=name: waits_for_the_others(n))
                           for name in ("stock", "deliveries", "handhelds")})
    result = await _orchestrator(runner).start(WEEKLY, Week("2026-12-21"), customer_code=CC)

    assert result.status == "done"
    assert result.output == Brief("stock:1 | deliveries:1 | handhelds:1")
    assert result.missing == ()
    assert runner.calls[-1] == "review"


async def test_every_step_is_recorded_with_its_input_output_and_attempts():
    store = InMemoryWorkflowStore()
    result = await _orchestrator(FakeRunner(), store).start(
        WEEKLY, Week("2026-12-21"), customer_code=CC, parent_run_id="schedule-7")

    run, steps = await store.load(CC, result.run_id)
    assert (run.workflow, run.status, run.parent_run_id) == ("weekly_review", "done", "schedule-7")
    assert run.input == {"start": "2026-12-21"}
    assert steps["stock"].input == {"start": "2026-12-21"}
    assert steps["stock"].output == {"name": "stock", "lines": ["stock line"]}
    assert (steps["stock"].stage, steps["review"].stage) == (0, 1)
    assert steps["review"].input == {"received": ["stock", "deliveries", "handhelds"],
                                     "missing": []}
    assert {s.attempts for s in steps.values()} == {1}
    assert run.finished_at == NOW


async def test_a_step_that_fails_once_is_tried_again_and_counts_two_attempts():
    tries = {"n": 0}

    async def flaky(given):
        tries["n"] += 1
        if tries["n"] == 1:
            raise TimeoutError("database slow")
        return Section("stock", ("ok",))

    store = InMemoryWorkflowStore()
    result = await _orchestrator(FakeRunner(stock=flaky), store).start(
        WEEKLY, Week("2026-12-21"), customer_code=CC)

    _, steps = await store.load(CC, result.run_id)
    assert result.status == "done"
    assert (steps["stock"].status, steps["stock"].attempts) == ("done", 2)


async def test_a_step_that_fails_twice_leaves_a_partial_report_that_names_the_missing_section():
    async def broken(given):
        raise TimeoutError("handheld feed unreachable")

    store = InMemoryWorkflowStore()
    result = await _orchestrator(FakeRunner(handhelds=broken), store).start(
        WEEKLY, Week("2026-12-21"), customer_code=CC)

    assert result.status == "partial"
    assert result.output == Brief("stock:1 | deliveries:1")
    assert result.missing == (("handhelds", "TimeoutError: handheld feed unreachable"),)
    _, steps = await store.load(CC, result.run_id)
    assert (steps["handhelds"].status, steps["handhelds"].attempts) == ("failed", 2)
    assert steps["review"].input["missing"] == [
        {"step": "handhelds", "reason": "TimeoutError: handheld feed unreachable"}]


async def test_review_is_told_what_is_missing_so_it_never_reads_silence_as_nothing_happened():
    seen = {}

    async def review(given):
        seen["missing"] = given.missing
        return Brief("ok")

    async def broken(given):
        raise RuntimeError("no rows")

    await _orchestrator(FakeRunner(deliveries=broken, review=review)).start(
        WEEKLY, Week("2026-12-21"), customer_code=CC)
    assert seen["missing"] == (("deliveries", "RuntimeError: no rows"),)


async def test_when_every_worker_fails_review_is_not_run_and_the_run_failed():
    async def broken(given):
        raise RuntimeError("down")

    runner = FakeRunner(stock=broken, deliveries=broken, handhelds=broken)
    result = await _orchestrator(runner).start(WEEKLY, Week("2026-12-21"), customer_code=CC)

    assert result.status == "failed"
    assert result.output is None
    assert "review" not in runner.calls
    assert [key for key, _ in result.missing] == ["stock", "deliveries", "handhelds", "review"]


async def test_a_result_of_the_wrong_type_is_a_failed_attempt_not_a_handed_on_result():
    async def wrong(given):
        return "a plain string"

    result = await _orchestrator(FakeRunner(stock=wrong)).start(
        WEEKLY, Week("2026-12-21"), customer_code=CC)
    assert result.missing == (("stock", "returned str, declared Section"),)


async def test_a_crash_mid_workflow_resumes_without_running_the_finished_steps_again():
    store = InMemoryWorkflowStore()

    async def process_dies(given):
        raise asyncio.CancelledError()

    first = FakeRunner(review=process_dies)
    with pytest.raises(asyncio.CancelledError):
        await _orchestrator(first, store).start(
            WEEKLY, Week("2026-12-21"), customer_code=CC, run_id="run-1")
    run, steps = await store.load(CC, "run-1")
    assert run.status == "running"
    assert {k: s.status for k, s in steps.items()} == {
        "stock": "done", "deliveries": "done", "handhelds": "done", "review": "running"}

    # an hour later another process picks the run up
    later = NOW + timedelta(hours=1)
    second = FakeRunner()
    resumed = await Orchestrator(AGENTS, second, store, may_resume=still_allowed, clock=lambda: later).resume(
        WEEKLY, customer_code=CC, run_id="run-1")

    assert second.calls == ["review"]
    assert resumed.status == "done"
    assert resumed.output == Brief("stock:1 | deliveries:1 | handhelds:1")
    assert {key for key, outcome in resumed.outcomes.items() if outcome.was_reused} == {
        "stock", "deliveries", "handhelds"}


async def test_a_run_whose_access_was_withdrawn_is_not_resumed_and_nothing_is_handed_on():
    """Plan C2: access is checked again on resume. A section stored before the crash was read
    under the scope of that time; if the run may no longer go on, it is not handed to Review."""
    store = InMemoryWorkflowStore()

    async def process_dies(given):
        raise asyncio.CancelledError()

    with pytest.raises(asyncio.CancelledError):
        await _orchestrator(FakeRunner(review=process_dies), store).start(
            WEEKLY, Week("2026-12-21"), customer_code=CC, run_id="run-3")

    asked = []

    async def withdrawn(run) -> bool:
        asked.append((run.customer_code, run.run_id))
        return False

    later = NOW + timedelta(hours=1)
    runner = FakeRunner()
    resumed = await Orchestrator(AGENTS, runner, store, may_resume=withdrawn,
                                 clock=lambda: later).resume(WEEKLY, customer_code=CC,
                                                             run_id="run-3")
    assert asked == [(CC, "run-3")]
    assert runner.calls == []
    assert (resumed.status, resumed.output) == ("failed", None)
    assert resumed.missing == (("review", "not run: access to the run was withdrawn"),)
    run, _ = await store.load(CC, "run-3")
    assert (run.status, run.finished_at) == ("failed", later)


async def test_a_run_that_is_still_being_worked_on_is_not_resumed_by_a_second_process():
    store = InMemoryWorkflowStore()

    async def process_dies(given):
        raise asyncio.CancelledError()

    with pytest.raises(asyncio.CancelledError):
        await _orchestrator(FakeRunner(review=process_dies), store).start(
            WEEKLY, Week("2026-12-21"), customer_code=CC, run_id="run-2")

    soon = NOW + timedelta(minutes=2)
    runner = FakeRunner()
    resumed = await Orchestrator(AGENTS, runner, store, may_resume=still_allowed, clock=lambda: soon).resume(
        WEEKLY, customer_code=CC, run_id="run-2")
    assert resumed is None
    assert runner.calls == []


async def test_resuming_a_finished_run_gives_its_stored_result_and_runs_nothing():
    store = InMemoryWorkflowStore()
    done = await _orchestrator(FakeRunner(), store).start(
        WEEKLY, Week("2026-12-21"), customer_code=CC)

    runner = FakeRunner()
    again = await _orchestrator(runner, store).resume(
        WEEKLY, customer_code=CC, run_id=done.run_id)
    assert runner.calls == []
    assert (again.status, again.output) == ("done", done.output)


async def test_a_run_of_another_tenant_or_unknown_id_is_not_found():
    store = InMemoryWorkflowStore()
    done = await _orchestrator(FakeRunner(), store).start(
        WEEKLY, Week("2026-12-21"), customer_code=CC)
    orchestrator = _orchestrator(FakeRunner(), store)
    assert await orchestrator.resume(WEEKLY, customer_code="other", run_id=done.run_id) is None
    assert await orchestrator.resume(WEEKLY, customer_code=CC, run_id="nope") is None


async def test_the_workflow_input_must_be_of_the_declared_type():
    with pytest.raises(PlanError, match="takes Week"):
        await _orchestrator(FakeRunner()).start(WEEKLY, Section("x", ()), customer_code=CC)


# ---- plan checks: a wrong workflow is refused before anything runs ----

def _check(plan, agents=AGENTS):
    _orchestrator(FakeRunner()).check(plan) if agents is AGENTS else Orchestrator(
        agents, FakeRunner(), InMemoryWorkflowStore(), may_resume=still_allowed).check(plan)


def test_a_step_whose_agent_writes_is_refused_because_writes_need_an_approved_action():
    writer = _worker("tasks", write_groups=frozenset({"actions"}))
    plan = WorkflowPlan.of("w", Week, (StepPlan("tasks", "tasks"),))
    with pytest.raises(PlanError, match="writes"):
        _check(plan, {**AGENTS, "tasks": writer})


def test_a_hand_off_between_types_that_do_not_match_is_refused():
    plan = WorkflowPlan.of("w", Week, (StepPlan("review", "review"),))
    with pytest.raises(PlanError, match="review takes Section"):
        _check(plan)
    plan = WorkflowPlan.of("w", Week, (StepPlan("stock", "stock"),),
                           (StepPlan("deliveries", "deliveries"),))
    with pytest.raises(PlanError, match="deliveries takes Week"):
        _check(plan)


def test_an_undeclared_agent_a_repeated_step_or_an_empty_stage_is_refused():
    with pytest.raises(PlanError, match="not declared"):
        _check(WorkflowPlan.of("w", Week, (StepPlan("s", "ghost"),)))
    with pytest.raises(PlanError, match="twice"):
        _check(WorkflowPlan.of("w", Week, (StepPlan("s", "stock"), StepPlan("s", "deliveries"))))
    with pytest.raises(PlanError, match="empty"):
        _check(WorkflowPlan.of("w", Week, ()))


def test_a_result_type_that_cannot_be_stored_is_refused_because_resume_needs_it():
    odd = _worker("odd", output_type=NotRecordable)
    with pytest.raises(PlanError, match="cannot be stored"):
        _check(WorkflowPlan.of("w", Week, (StepPlan("odd", "odd"),)), {**AGENTS, "odd": odd})


def test_a_declaration_broken_on_its_own_is_refused_by_the_registry_rules():
    bad_tier = _worker("stock", minimum_tier="huge")
    with pytest.raises(PlanError, match="tier"):
        _check(WorkflowPlan.of("w", Week, (StepPlan("stock", "stock"),)),
               {**AGENTS, "stock": bad_tier})
