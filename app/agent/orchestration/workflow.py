"""A workflow plan: which agents run, in which stages, and what each is handed (Gate 2, chunk H).

A workflow is a list of stages. The steps of one stage run at the same time; every step of a
later stage is handed the typed results of the stage before it. That gives the orchestrator
its three moves and no others:

- run one: a stage with one step (Ask today);
- run in parallel: a stage with several steps (Stock, Deliveries and Handhelds in the weekly
  review);
- hand off: a later stage (Review is handed the three sections). Its agents are declared to
  take `Handoff[Section]`, which is what they receive: the sections that exist and the steps
  that are missing (`handoff.py`).

A plan is checked against the declared agents before anything runs (`check_plan`), so a wrong
workflow fails in tests and at start-up, never half way through a person's report.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import Mapping, Protocol, runtime_checkable

from app.agent.orchestration.agents import AgentSpec, RegistryError, check_declaration
from app.agent.orchestration.handoff import Handoff, is_handoff_of, type_name


#: the most steps a workflow may have; the Postgres state reloads at most this many
#: (`app/services/agent_workflows/store.py` MAX_STEPS_PER_RUN is kept above it, by a test)
MAX_WORKFLOW_STEPS = 100


class PlanError(ValueError):
    """A workflow plan that breaks one of the orchestrator's rules."""


@runtime_checkable
class Recordable(Protocol):
    """A typed value the workflow state can store and give back after a crash."""

    def to_record(self) -> dict:
        """The value as plain JSON data; `from_record` of it gives an equal value."""

    @classmethod
    def from_record(cls, data: dict) -> "Recordable":
        """The value back from `to_record`'s data."""


@dataclass(frozen=True, slots=True)
class StepPlan:
    """One step: a key unique in the workflow, and the declared agent that runs it."""

    key: str
    agent: str


@dataclass(frozen=True, slots=True)
class WorkflowPlan:
    """A named, versioned workflow: the type it starts from and its stages, in order."""

    name: str
    #: bumped by hand when a step's rules change without its declaration changing, such as a
    #: report builder's new definition; a run is only resumed under the version it started with
    version: str
    input_type: type
    stages: tuple[tuple[StepPlan, ...], ...]

    @classmethod
    def of(cls, name: str, version: str, input_type: type,
           *stages: tuple[StepPlan, ...]) -> "WorkflowPlan":
        return cls(name=name, version=version, input_type=input_type,
                   stages=tuple(tuple(s) for s in stages))


def plan_version(plan: WorkflowPlan, agents: Mapping[str, AgentSpec]) -> str:
    """The version a run records: the plan's own, plus a fingerprint of its steps' agents.

    The fingerprint changes on its own when a step's agent is declared differently (its types,
    groups, tier, checks or profile), so a swapped agent is caught even if nobody bumped the
    plan's version. (weekly review "2026-12-22") -> "2026-12-22+3f9a1c2b7d4e"
    """
    parts = [plan.name, plan.version, type_name(plan.input_type)]
    for index, stage in enumerate(plan.stages):
        for step in stage:
            agent = agents[step.agent]
            parts.append("|".join((
                str(index), step.key, agent.name, agent.profile, type_name(agent.input_type),
                type_name(agent.output_type), ",".join(sorted(agent.read_groups)),
                ",".join(sorted(agent.write_groups)), agent.minimum_tier,
                ",".join(agent.added_guards))))
    digest = hashlib.sha256("\n".join(parts).encode()).hexdigest()[:12]
    return f"{plan.version}+{digest}"


def check_plan(plan: WorkflowPlan, agents: Mapping[str, AgentSpec]) -> None:
    """Nothing when the plan can run; otherwise a `PlanError` naming the rule it breaks.

    (stock, deliveries, handhelds then review) -> None ; (a step whose agent writes) -> PlanError
    "writes" ; (review handed a Week) -> PlanError "review takes Section, ..."
    """
    # Step 1: Refuse an empty plan or stage and a repeated key, because the stored steps are
    # found by key on resume and an empty stage would hand nothing on.
    if not plan.stages or any(not stage for stage in plan.stages):
        raise PlanError(f"workflow {plan.name!r} has an empty stage")
    keys = [step.key for stage in plan.stages for step in stage]
    if len(keys) > MAX_WORKFLOW_STEPS:
        raise PlanError(f"workflow {plan.name!r} has {len(keys)} steps; the most is "
                        f"{MAX_WORKFLOW_STEPS}, so that a resume reloads every one")
    repeated = sorted({key for key in keys if keys.count(key) > 1})
    if repeated:
        raise PlanError(f"workflow {plan.name!r} names step(s) {repeated} twice")
    _require_storable(plan.input_type, f"workflow {plan.name!r} input")
    # Step 2: Check each step's agent on its own: declared, valid, read only and storable.
    for stage in plan.stages:
        for step in stage:
            _check_step_agent(plan, step, agents)
    # Step 3: Check every hand-off is typed end to end, as the agent will really receive it:
    # the workflow input for the first stage, `Handoff[T]` of the stage before for the others.
    given, given_by = plan.input_type, "the workflow"
    for index, stage in enumerate(plan.stages):
        for step in stage:
            agent = agents[step.agent]
            fits = (is_handoff_of(agent.input_type, given) if index
                    else agent.input_type is given)
            if not fits:
                wanted = Handoff[given] if index else given
                raise PlanError(
                    f"{step.key} takes {type_name(agent.input_type)}, but {given_by} hands on "
                    f"{type_name(wanted)}")
        outputs = {agents[step.agent].output_type for step in stage}
        if len(outputs) > 1:
            names = sorted(t.__name__ for t in outputs)
            raise PlanError(f"the steps of one stage return different types {names}")
        given, given_by = outputs.pop(), f"stage {[step.key for step in stage]}"


def _check_step_agent(plan: WorkflowPlan, step: StepPlan, agents: Mapping[str, AgentSpec]) -> None:
    """Refuse a step whose agent is unknown, wrongly declared, writes, or returns unstorable data.

    (stock worker) -> None ; (ghost) -> PlanError "not declared"
    """
    agent = agents.get(step.agent)
    if agent is None:
        raise PlanError(f"step {step.key!r}: agent {step.agent!r} is not declared")
    try:
        check_declaration(agent)
    except RegistryError as error:
        raise PlanError(str(error)) from error
    # writes are proposed as typed actions and run by the approval executor, never by a step
    if agent.can_write:
        raise PlanError(
            f"step {step.key!r}: agent {agent.name!r} writes; a workflow step only reads, and a "
            f"change is proposed for approval instead")
    _require_storable(agent.output_type, f"step {step.key!r} result")


def _require_storable(value_type: type, what: str) -> None:
    """Refuse a type without `to_record` and `from_record`, because resume rebuilds it."""
    if not (callable(getattr(value_type, "to_record", None))
            and callable(getattr(value_type, "from_record", None))):
        raise PlanError(f"{what} {value_type.__name__} cannot be stored: it needs "
                        f"to_record and from_record")
