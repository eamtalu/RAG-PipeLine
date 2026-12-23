"""Chunk 408 (Gate 2 chunk H): the orchestrator runs a workflow's steps, keeps their state, resumes.

A workflow is stages of steps. The steps of one stage run at the same time; each later stage is
handed a typed `Handoff` of the stage before: its results and the steps that are missing. Every
attempt is recorded as it starts and ends, so a run that stopped half way is resumed without
running its finished steps again. A step that fails is tried once more, counted across restarts;
if it still fails the run goes on without it and names it with a safe failure code.

The weekly review is the example throughout: Stock, Deliveries and Handhelds read in parallel,
then Review is handed their sections. The review of chunk 408 (Codex, 22 Dec 2026) added the
tests marked "review": access before any stored data, claim ownership, the real hand-off type,
retries across restarts, and no exception text in the state.
"""

import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

import pytest

from app.agent.orchestration.agents import AgentSpec
from app.agent.orchestration.handoff import FAILURE_MESSAGES, Handoff, Missing, accepts
from app.agent.orchestration.orchestrator import Orchestrator
from app.agent.orchestration.workflow import (
    MAX_WORKFLOW_STEPS, PlanError, StepPlan, WorkflowPlan)
from app.agent.orchestration.workflow_state import ClaimLost, InMemoryWorkflowStore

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
                   input_type=Handoff[Section], output_type=Brief, minimum_tier="strong")
AGENTS = {spec.name: spec for spec in
          (_worker("stock"), _worker("deliveries"), _worker("handhelds"), REVIEW)}
WEEKLY = WorkflowPlan.of(
    "weekly_review", "2026-12-22", Week,
    (StepPlan("stock", "stock"), StepPlan("deliveries", "deliveries"),
     StepPlan("handhelds", "handhelds")),
    (StepPlan("review", "review"),),
)


async def still_allowed(run) -> bool:
    return True


class FakeRunner:
    """Runs each agent with a scripted behaviour, records every call, and enforces the declared
    input type the way the real runner will, so a hand-off mismatch cannot hide here."""

    def __init__(self, **behaviours):
        self.behaviours = behaviours
        self.calls: list[str] = []

    async def run(self, agent, given, *, customer_code, run_id, is_last_attempt=True,
                  progress=None):
        if not accepts(agent.input_type, given):
            pytest.fail(f"{agent.name} was given {type(given).__name__}")
        self.calls.append(agent.name)
        behaviour = self.behaviours.get(agent.name)
        if behaviour is not None:
            return await behaviour(given)
        if agent.name == "review":
            return Brief(" | ".join(f"{s.name}:{len(s.lines)}" for s in given.outputs))
        return Section(agent.name, (f"{agent.name} line",))


def _orchestrator(runner, store=None, *, at=NOW, **over) -> Orchestrator:
    clock = at if callable(at) else (lambda: at)
    return Orchestrator(AGENTS, runner, store or InMemoryWorkflowStore(),
                        clock=clock, **{"may_resume": still_allowed, **over})


async def _process_dies(given):
    raise asyncio.CancelledError()


async def _stopped_in_review(store, run_id, **behaviours):
    """A weekly review whose process died while Review ran, its three sections stored."""
    with pytest.raises(asyncio.CancelledError):
        await _orchestrator(FakeRunner(review=_process_dies, **behaviours), store).start(
            WEEKLY, Week("2026-12-21"), customer_code=CC, run_id=run_id)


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
    assert result.missing == (Missing("handhelds", "timeout"),)
    assert result.missing[0].message == "the source did not answer in time"
    _, steps = await store.load(CC, result.run_id)
    assert (steps["handhelds"].status, steps["handhelds"].attempts) == ("failed", 2)
    assert steps["handhelds"].failure == "timeout"
    assert steps["review"].input["missing"] == [{"step": "handhelds", "failure": "timeout"}]


async def test_review_is_told_what_is_missing_so_it_never_reads_silence_as_nothing_happened():
    seen = {}

    async def review(given):
        seen["missing"] = given.missing
        return Brief("ok")

    async def broken(given):
        raise RuntimeError("no rows")

    await _orchestrator(FakeRunner(deliveries=broken, review=review)).start(
        WEEKLY, Week("2026-12-21"), customer_code=CC)
    assert seen["missing"] == (Missing("deliveries", "error"),)


async def test_review_exception_text_is_never_stored_or_handed_on():
    """Review: an error message can carry data (a query, a customer's value); the state and
    the next agent get only an approved code, and the text stays in the server log."""
    seen = {}

    async def review(given):
        seen["handoff"] = given
        return Brief("ok")

    async def leaky(given):
        raise RuntimeError("SELECT * FROM orders WHERE customer='Brighton Foods' failed")

    store = InMemoryWorkflowStore()
    result = await _orchestrator(FakeRunner(stock=leaky, review=review), store).start(
        WEEKLY, Week("2026-12-21"), customer_code=CC)

    _, steps = await store.load(CC, result.run_id)
    stored = repr(steps) + repr(seen["handoff"].to_record()) + repr(result.missing)
    assert "Brighton Foods" not in stored and "SELECT" not in stored
    assert steps["stock"].failure == "error"
    assert set(FAILURE_MESSAGES) >= {m.failure for m in result.missing}
    with pytest.raises(ValueError):
        Missing("stock", "RuntimeError: anything")


async def test_when_every_worker_fails_review_is_not_run_and_the_run_failed():
    async def broken(given):
        raise RuntimeError("down")

    runner = FakeRunner(stock=broken, deliveries=broken, handhelds=broken)
    result = await _orchestrator(runner).start(WEEKLY, Week("2026-12-21"), customer_code=CC)

    assert result.status == "failed"
    assert result.output is None
    assert "review" not in runner.calls
    assert result.missing == (Missing("stock", "error"), Missing("deliveries", "error"),
                              Missing("handhelds", "error"), Missing("review", "not_run"))


async def test_a_result_of_the_wrong_type_is_a_failed_attempt_not_a_handed_on_result():
    async def wrong(given):
        return "a plain string"

    result = await _orchestrator(FakeRunner(stock=wrong)).start(
        WEEKLY, Week("2026-12-21"), customer_code=CC)
    assert result.missing == (Missing("stock", "wrong_result"),)


async def test_a_crash_mid_workflow_resumes_without_running_the_finished_steps_again():
    store = InMemoryWorkflowStore()
    await _stopped_in_review(store, "run-1")
    run, steps = await store.load(CC, "run-1")
    assert run.status == "running"
    assert {k: s.status for k, s in steps.items()} == {
        "stock": "done", "deliveries": "done", "handhelds": "done", "review": "running"}

    # an hour later another process picks the run up
    second = FakeRunner()
    resumed = await _orchestrator(second, store, at=NOW + timedelta(hours=1)).resume(
        WEEKLY, customer_code=CC, run_id="run-1")

    assert second.calls == ["review"]
    assert resumed.status == "done"
    assert resumed.output == Brief("stock:1 | deliveries:1 | handhelds:1")
    assert {key for key, outcome in resumed.outcomes.items() if outcome.was_reused} == {
        "stock", "deliveries", "handhelds"}


# ---- review finding 1: access is checked before any stored data is returned ----

async def test_review_a_stopped_run_whose_access_was_withdrawn_returns_no_step_data():
    store = InMemoryWorkflowStore()
    await _stopped_in_review(store, "run-3")
    asked = []

    async def withdrawn(run) -> bool:
        asked.append((run.customer_code, run.run_id))
        return False

    later = NOW + timedelta(hours=1)
    runner = FakeRunner()
    resumed = await _orchestrator(runner, store, at=later, may_resume=withdrawn).resume(
        WEEKLY, customer_code=CC, run_id="run-3")

    assert asked == [(CC, "run-3")]
    assert runner.calls == []
    assert (resumed.status, resumed.output, resumed.outcomes) == ("failed", None, {})
    assert {m.failure for m in resumed.missing} == {"access_withdrawn"}
    run, _ = await store.load(CC, "run-3")
    assert (run.status, run.finished_at) == ("failed", later)


async def test_review_a_finished_run_is_not_returned_once_access_is_withdrawn():
    store = InMemoryWorkflowStore()
    done = await _orchestrator(FakeRunner(), store).start(
        WEEKLY, Week("2026-12-21"), customer_code=CC)

    async def withdrawn(run) -> bool:
        return False

    again = await _orchestrator(FakeRunner(), store, may_resume=withdrawn).resume(
        WEEKLY, customer_code=CC, run_id=done.run_id)
    assert (again.status, again.output, again.outcomes) == ("failed", None, {})
    run, _ = await store.load(CC, done.run_id)
    assert run.status == "done"  # the stored ending is left as it was


async def test_resuming_a_finished_run_gives_its_stored_result_and_runs_nothing():
    store = InMemoryWorkflowStore()
    done = await _orchestrator(FakeRunner(), store).start(
        WEEKLY, Week("2026-12-21"), customer_code=CC)

    runner = FakeRunner()
    again = await _orchestrator(runner, store).resume(
        WEEKLY, customer_code=CC, run_id=done.run_id)
    assert runner.calls == []
    assert (again.status, again.output) == ("done", done.output)


# ---- review finding 2: the claim is owned, renewed while working, and checked on write ----

async def test_a_run_that_is_still_being_worked_on_is_not_resumed_by_a_second_process():
    store = InMemoryWorkflowStore()
    await _stopped_in_review(store, "run-2")

    runner = FakeRunner()
    resumed = await _orchestrator(runner, store, at=NOW + timedelta(minutes=2)).resume(
        WEEKLY, customer_code=CC, run_id="run-2")
    assert resumed is None
    assert runner.calls == []


async def test_review_a_healthy_slow_step_renews_its_claim_and_is_not_taken_over():
    store = InMemoryWorkflowStore()
    now = {"t": NOW}
    release = asyncio.Event()

    async def slow_review(given):
        await release.wait()
        return Brief("slow but fine")

    first = _orchestrator(FakeRunner(review=slow_review), store, at=lambda: now["t"],
                          renew_every_seconds=0.01)
    running = asyncio.ensure_future(first.start(WEEKLY, Week("2026-12-21"), customer_code=CC,
                                                run_id="run-slow"))
    await asyncio.sleep(0.02)
    now["t"] = NOW + timedelta(minutes=30)  # Review has been working for half an hour
    await asyncio.sleep(0.05)               # the keeper renews at the new time

    other = FakeRunner()
    assert await _orchestrator(other, store, at=now["t"]).resume(
        WEEKLY, customer_code=CC, run_id="run-slow") is None
    release.set()
    result = await running
    assert (result.status, result.output) == ("done", Brief("slow but fine"))
    assert other.calls == []


async def test_review_a_process_that_lost_its_claim_cannot_overwrite_the_new_owner():
    store = InMemoryWorkflowStore()
    release = asyncio.Event()

    async def stalled_review(given):
        await release.wait()
        return Brief("late answer from the old owner")

    # the first owner never renews (a stalled process), so the run looks abandoned
    first = _orchestrator(FakeRunner(review=stalled_review), store, renew_every_seconds=3600)
    running = asyncio.ensure_future(first.start(WEEKLY, Week("2026-12-21"), customer_code=CC,
                                                run_id="run-taken"))
    await asyncio.sleep(0.02)
    later = NOW + timedelta(hours=1)
    assert await store.try_claim(CC, "run-taken", claimed_by="new-owner", now=later,
                                 stale_before=later - timedelta(minutes=10))

    release.set()
    with pytest.raises(ClaimLost):
        await running
    run, steps = await store.load(CC, "run-taken")
    assert (run.status, run.claimed_by) == ("running", "new-owner")
    assert steps["review"].status == "running" and steps["review"].output is None


# ---- review finding 3: the declared hand-off type is what the next agent receives ----

async def test_review_review_receives_the_handoff_it_declared():
    seen = {}

    async def review(given):
        seen["given"] = given
        return Brief("ok")

    await _orchestrator(FakeRunner(review=review)).start(
        WEEKLY, Week("2026-12-21"), customer_code=CC)
    assert accepts(REVIEW.input_type, seen["given"])
    assert seen["given"].item_type is Section
    assert seen["given"].received == ("stock", "deliveries", "handhelds")


def test_review_a_later_stage_declared_to_take_a_bare_result_is_refused():
    bare = AgentSpec(name="bare_review", job="Relate.", profile="analytics",
                     input_type=Section, output_type=Brief)
    plan = WorkflowPlan.of("w", "1", Week, (StepPlan("stock", "stock"),),
                           (StepPlan("bare_review", "bare_review"),))
    with pytest.raises(PlanError, match=r"takes Section, but .* hands on Handoff\[Section\]"):
        _check(plan, {**AGENTS, "bare_review": bare})


# ---- review finding 4: the retry limit holds across restarts ----

async def test_review_a_step_interrupted_on_its_last_attempt_is_not_run_again_on_resume():
    store = InMemoryWorkflowStore()
    calls = {"n": 0}

    async def fails_then_dies(given):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("first attempt fails")
        raise asyncio.CancelledError()  # the process dies during the second attempt

    with pytest.raises(asyncio.CancelledError):
        await _orchestrator(FakeRunner(stock=fails_then_dies), store).start(
            WEEKLY, Week("2026-12-21"), customer_code=CC, run_id="run-retry")

    resumed = await _orchestrator(FakeRunner(stock=fails_then_dies), store,
                                  at=NOW + timedelta(hours=1)).resume(
        WEEKLY, customer_code=CC, run_id="run-retry")
    assert calls["n"] == 2  # never a third or fourth attempt
    assert resumed.status == "partial"
    assert Missing("stock", "interrupted") in resumed.missing
    _, steps = await store.load(CC, "run-retry")
    assert (steps["stock"].status, steps["stock"].attempts) == ("failed", 2)


async def test_review_a_step_that_used_up_its_retries_stays_failed_after_a_restart():
    store = InMemoryWorkflowStore()

    async def broken(given):
        raise TimeoutError()

    await _stopped_in_review(store, "run-failed", handhelds=broken)
    runner = FakeRunner()
    resumed = await _orchestrator(runner, store, at=NOW + timedelta(hours=1)).resume(
        WEEKLY, customer_code=CC, run_id="run-failed")
    assert runner.calls == ["review"]
    assert resumed.missing == (Missing("handhelds", "timeout"),)


async def test_a_step_interrupted_on_its_first_attempt_gets_its_one_retry_on_resume():
    store = InMemoryWorkflowStore()
    await _stopped_in_review(store, "run-one-left")
    runner = FakeRunner()
    resumed = await _orchestrator(runner, store, at=NOW + timedelta(hours=1)).resume(
        WEEKLY, customer_code=CC, run_id="run-one-left")
    _, steps = await store.load(CC, "run-one-left")
    assert (resumed.status, steps["review"].attempts) == ("done", 2)


# ---- second review, 22 Dec 2026 ----

async def test_review2_a_stage_stopped_by_a_crash_stops_and_waits_for_all_its_workers():
    """Stock is cancelled while Deliveries still waits for data: Deliveries must be stopped
    before the stage exits, so it cannot save a result after the run let go of its claim."""
    store = InMemoryWorkflowStore()
    deliveries_waiting = asyncio.Event()
    finished = {"deliveries": False}

    async def stock_dies(given):
        await deliveries_waiting.wait()
        raise asyncio.CancelledError()

    async def slow_deliveries(given):
        deliveries_waiting.set()
        await asyncio.sleep(0.2)
        finished["deliveries"] = True
        return Section("deliveries", ("late",))

    with pytest.raises(asyncio.CancelledError):
        await _orchestrator(FakeRunner(stock=stock_dies, deliveries=slow_deliveries),
                            store).start(WEEKLY, Week("2026-12-21"), customer_code=CC,
                                         run_id="run-stop")
    await asyncio.sleep(0.3)  # long enough for a worker left running to save its result
    _, steps = await store.load(CC, "run-stop")
    assert finished["deliveries"] is False
    assert steps["deliveries"].status == "running" and steps["deliveries"].output is None


async def test_review2_a_run_started_under_another_version_is_not_resumed_or_mixed():
    """Monday's Stock section was made under the old rules; after a deploy with new rules the
    run is not finished with it, and it says a fresh run is needed."""
    store = InMemoryWorkflowStore()
    await _stopped_in_review(store, "run-old")

    new_rules = WorkflowPlan.of("weekly_review", "2026-12-29", Week, *WEEKLY.stages)
    runner = FakeRunner()
    resumed = await _orchestrator(runner, store, at=NOW + timedelta(hours=1)).resume(
        new_rules, customer_code=CC, run_id="run-old")

    assert runner.calls == []
    assert (resumed.status, resumed.output, resumed.outcomes) == ("failed", None, {})
    assert {m.failure for m in resumed.missing} == {"workflow_changed"}
    assert "fresh run" in resumed.missing[0].message


async def test_review3_a_wrong_version_worker_declines_and_leaves_the_run_for_the_right_one():
    """During a rolling deploy or a rollback, a process on another version declines without
    changing the stored run; a process on the run's own version then finishes it."""
    store = InMemoryWorkflowStore()
    await _stopped_in_review(store, "run-rolling")
    newer = WorkflowPlan.of("weekly_review", "2026-12-29", Week, *WEEKLY.stages)
    later = NOW + timedelta(hours=1)

    declined = await _orchestrator(FakeRunner(), store, at=later).resume(
        newer, customer_code=CC, run_id="run-rolling")
    assert {m.failure for m in declined.missing} == {"workflow_changed"}
    run, _ = await store.load(CC, "run-rolling")
    assert (run.status, run.claimed_by, run.claimed_at) == ("running", run.claimed_by, NOW)

    right = FakeRunner()
    resumed = await _orchestrator(right, store, at=later).resume(
        WEEKLY, customer_code=CC, run_id="run-rolling")
    assert (resumed.status, right.calls) == ("done", ["review"])


async def test_review3_a_second_cancellation_still_waits_for_every_worker_to_stop():
    """The stage is cancelled, its workers start cleaning up, and the stage is cancelled again:
    it must still wait for them, then raise the cancellation."""
    started = asyncio.Event()
    cleaned = {"deliveries": False}

    async def careful_deliveries(given):
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            await asyncio.sleep(0.1)  # closing a connection, say
            cleaned["deliveries"] = True
            raise

    running = asyncio.ensure_future(_orchestrator(FakeRunner(deliveries=careful_deliveries)).start(
        WEEKLY, Week("2026-12-21"), customer_code=CC))
    await started.wait()
    running.cancel()
    await asyncio.sleep(0.01)
    running.cancel()  # a second cancellation while the worker cleans up
    with pytest.raises(asyncio.CancelledError):
        await running
    assert cleaned["deliveries"] is True


async def test_review2_a_changed_agent_behind_a_step_changes_the_version_on_its_own():
    """Swapping the agent behind the stock step (new groups, here) is caught even when nobody
    bumped the plan's version."""
    store = InMemoryWorkflowStore()
    await _stopped_in_review(store, "run-swap")
    swapped = {**AGENTS, "stock": _worker("stock", read_groups=frozenset({"logs"}))}

    resumed = await Orchestrator(swapped, FakeRunner(), store, may_resume=still_allowed,
                                 clock=lambda: NOW + timedelta(hours=1)).resume(
        WEEKLY, customer_code=CC, run_id="run-swap")
    assert {m.failure for m in resumed.missing} == {"workflow_changed"}


def test_review2_a_plan_with_more_steps_than_the_state_can_reload_is_refused():
    many = tuple(StepPlan(f"s{i}", "stock") for i in range(MAX_WORKFLOW_STEPS + 1))
    with pytest.raises(PlanError, match="steps"):
        _check(WorkflowPlan.of("big", "1", Week, many))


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
    Orchestrator(agents, FakeRunner(), InMemoryWorkflowStore(),
                 may_resume=still_allowed).check(plan)


def test_a_step_whose_agent_writes_is_refused_because_writes_need_an_approved_action():
    writer = _worker("tasks", write_groups=frozenset({"actions"}))
    plan = WorkflowPlan.of("w", "1", Week, (StepPlan("tasks", "tasks"),))
    with pytest.raises(PlanError, match="writes"):
        _check(plan, {**AGENTS, "tasks": writer})


def test_a_hand_off_between_types_that_do_not_match_is_refused():
    plan = WorkflowPlan.of("w", "1", Week, (StepPlan("review", "review"),))
    with pytest.raises(PlanError, match=r"review takes Handoff\[Section\], but the workflow"):
        _check(plan)
    plan = WorkflowPlan.of("w", "1", Week, (StepPlan("stock", "stock"),),
                           (StepPlan("deliveries", "deliveries"),))
    with pytest.raises(PlanError, match="deliveries takes Week"):
        _check(plan)


def test_an_undeclared_agent_a_repeated_step_or_an_empty_stage_is_refused():
    with pytest.raises(PlanError, match="not declared"):
        _check(WorkflowPlan.of("w", "1", Week, (StepPlan("s", "ghost"),)))
    with pytest.raises(PlanError, match="twice"):
        _check(WorkflowPlan.of("w", "1", Week,
                               (StepPlan("s", "stock"), StepPlan("s", "deliveries"))))
    with pytest.raises(PlanError, match="empty"):
        _check(WorkflowPlan.of("w", "1", Week, ()))


def test_a_result_type_that_cannot_be_stored_is_refused_because_resume_needs_it():
    odd = _worker("odd", output_type=NotRecordable)
    with pytest.raises(PlanError, match="cannot be stored"):
        _check(WorkflowPlan.of("w", "1", Week, (StepPlan("odd", "odd"),)), {**AGENTS, "odd": odd})


def test_a_declaration_broken_on_its_own_is_refused_by_the_registry_rules():
    bad_tier = _worker("stock", minimum_tier="huge")
    with pytest.raises(PlanError, match="tier"):
        _check(WorkflowPlan.of("w", "1", Week, (StepPlan("stock", "stock"),)),
               {**AGENTS, "stock": bad_tier})
