"""The agent registry: every agent the platform can run, declared once (Gate 2, chunk G).

An agent is a profile with a declared contract: the type it takes, the type it returns, the
tool groups it may read and write, the least tier it runs on, the checks it adds to the
platform's own, and the kinds of work it answers. All agents run on the same `GroundedAgent`
runtime; a declaration changes what an agent is offered, never how a run is guarded.

The run plan (`run_plan.plan_run`) reads the registry to choose the agent for a message, and
the orchestrator (`orchestrator.py`, chunk H) reads it to hand one agent's typed result on. The
rules that keep Ask safe are checked when a registry is built, so a wrong declaration fails at
start-up and in tests, not in front of a person:

- every kind of work has exactly one agent;
- an agent that writes answers only work that is an action, so the agent for unknown work
  only reads (doubt may widen reading, never writing);
- a group is either read or written by an agent, never both;
- the tier exists, and an added check is one the platform knows (`safeguards.PROFILE_CHECKS`).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping

from app.agent.contracts import TIERS, AgentRequest, AgentResult
from app.agent.intent.decision import UNKNOWN
from app.agent.orchestration.handoff import is_handoff_of
from app.agent.intent.scores import WORK_KINDS
from app.agent.safeguards import PROFILE_CHECKS

ANALYST, ACTIONS = "analyst", "actions"
#: every kind of work a message can be, the classifier's kinds plus "unknown"
ALL_WORK = (*WORK_KINDS, UNKNOWN)
ACTION_WORK = "action"


class RegistryError(ValueError):
    """A declaration that breaks one of the registry's rules."""


@dataclass(frozen=True, slots=True)
class AgentSpec:
    """One agent as declared: what it is for, what it takes and returns, what it may touch."""

    name: str
    #: one line on the agent's job, for people reading traces and the registry
    job: str
    #: the profile file its instructions come from (app/agent/profiles/<profile>.yaml)
    profile: str
    #: a plain type, or `Handoff[T]` for a later workflow stage handed the results of type T
    input_type: Any
    output_type: type
    read_groups: frozenset[str] = frozenset()
    write_groups: frozenset[str] = frozenset()
    minimum_tier: str = "fast"
    #: checks this agent adds to the platform's own; they come from `PROFILE_CHECKS`
    added_guards: tuple[str, ...] = ()
    #: the kinds of work a message routed to this agent can be; empty for a workflow worker
    works: frozenset[str] = frozenset()

    @property
    def can_write(self) -> bool:
        return bool(self.write_groups)


@dataclass(frozen=True, slots=True)
class AgentRegistry:
    """The declared agents, checked as a whole. Build one with `AgentRegistry.of`."""

    agents: Mapping[str, AgentSpec]
    by_work: Mapping[str, str]

    @classmethod
    def of(cls, *specs: AgentSpec) -> "AgentRegistry":
        """A registry of these agents, or a `RegistryError` naming the rule a declaration breaks.

        (analyst for lookup..unknown, actions for action) -> AgentRegistry ;
        (analyst alone) -> RegistryError "no agent answers ['action']" ;
        (an analyst that writes) -> RegistryError "agent 'analyst' writes, so it may answer only
        action work": unknown work therefore always reaches an agent that only reads
        """
        # Step 1: Check each declaration alone, so that the error names the one agent at fault.
        agents: dict[str, AgentSpec] = {}
        for spec in specs:
            if spec.name in agents:
                raise RegistryError(f"agent {spec.name!r} is declared twice")
            check_declaration(spec)
            agents[spec.name] = spec
        # Step 2: Give every kind of work exactly one agent, otherwise a message of that kind
        # would have no one to answer it, or two that could each claim it.
        by_work: dict[str, str] = {}
        for spec in specs:
            for work in spec.works:
                if work in by_work:
                    raise RegistryError(
                        f"work {work!r} is claimed by two agents: "
                        f"{by_work[work]!r} and {spec.name!r}")
                by_work[work] = spec.name
        missing = [work for work in ALL_WORK if work not in by_work]
        if missing:
            raise RegistryError(f"no agent answers {missing}")
        return cls(agents=agents, by_work=by_work)

    @property
    def names(self) -> tuple[str, ...]:
        return tuple(self.agents)

    def get(self, name: str) -> AgentSpec:
        """The declared agent of this name; KeyError for a name nobody declared."""
        return self.agents[name]

    def for_work(self, work: str) -> AgentSpec:
        """The agent that answers this kind of work; work the registry does not know is unknown.

        ("lookup") -> analyst ; ("action") -> actions ; ("poetry") -> the agent for "unknown"
        """
        return self.agents[self.by_work.get(work, self.by_work[UNKNOWN])]

    def can_hand_off(self, from_agent: str, to_agent: str) -> bool:
        """Whether the second agent takes the hand-off of the first agent's results.

        (stock worker returning Facts, review taking Handoff[Facts]) -> True ; the other way, or
        review taking a bare Facts -> False, because a later stage is given a `Handoff`
        """
        return is_handoff_of(self.get(to_agent).input_type, self.get(from_agent).output_type)


def check_declaration(spec: AgentSpec) -> None:
    """Refuse a declaration that is wrong on its own: tier, checks, groups, works."""
    if spec.minimum_tier not in TIERS:
        raise RegistryError(
            f"agent {spec.name!r}: tier {spec.minimum_tier!r} is not one of {TIERS}")
    unknown_guards = [g for g in spec.added_guards if g not in PROFILE_CHECKS]
    if unknown_guards:
        raise RegistryError(
            f"agent {spec.name!r}: unknown guard(s) {unknown_guards}; "
            f"an agent may add only {list(PROFILE_CHECKS)}")
    both = spec.read_groups & spec.write_groups
    if both:
        raise RegistryError(f"agent {spec.name!r} both reads and writes {sorted(both)}")
    unknown_work = sorted(spec.works - set(ALL_WORK))
    if unknown_work:
        raise RegistryError(f"agent {spec.name!r}: unknown work {unknown_work}")
    # unclear work must never reach a tool that changes something
    if spec.can_write and spec.works - {ACTION_WORK}:
        raise RegistryError(
            f"agent {spec.name!r} writes, so it may answer only action work, "
            f"not {sorted(spec.works - {ACTION_WORK})}")


#: the two agents of the Ask path, one profile, told apart by what they may touch
ASK_AGENTS = AgentRegistry.of(
    AgentSpec(
        name=ANALYST,
        job="Answer a warehouse question from the data, reading only.",
        profile="analytics",
        input_type=AgentRequest,
        output_type=AgentResult,
        read_groups=frozenset({"analytics", "logs"}),
        minimum_tier="fast",
        works=frozenset({"lookup", "analysis", "diagnosis", UNKNOWN}),
    ),
    AgentSpec(
        name=ACTIONS,
        job="Propose a reminder, a schedule or a watch for the person to confirm.",
        profile="analytics",
        input_type=AgentRequest,
        output_type=AgentResult,
        read_groups=frozenset({"analytics", "logs"}),
        write_groups=frozenset({"actions"}),
        minimum_tier="standard",
        works=frozenset({ACTION_WORK}),
    ),
)
