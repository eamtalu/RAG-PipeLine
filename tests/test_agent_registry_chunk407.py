"""Chunk 407 (Gate 2, chunk G): the agent registry.

An agent is declared, not hard-coded: its job, its profile, the type it takes and the type it
returns, the tool groups it reads and writes, the least tier it runs on, and the kinds of work
it answers. The run plan reads the registry, so a new agent is a new declaration, and the
rules that keep Ask safe are checked when the registry is built, not hoped for at run time:
every kind of work has exactly one agent, and the agent for unknown work can never write.
"""

from dataclasses import replace

import pytest

from app.agent.contracts import AgentRequest, AgentResult
from app.agent.intent.decision import IntentResult
from app.agent.orchestration.handoff import Handoff
from app.agent.orchestration.agents import (
    ASK_AGENTS,
    AgentRegistry,
    AgentSpec,
    RegistryError,
)
from app.agent.orchestration.run_plan import ACTIONS, ANALYST, plan_run
from app.agent.profiles import profile_names

ANALYST_SPEC = ASK_AGENTS.get(ANALYST)
ACTIONS_SPEC = ASK_AGENTS.get(ACTIONS)


def _intent(**over) -> IntentResult:
    fields = {"scope": "in_scope", "work": "lookup", "capabilities": frozenset({"analytics"}),
              "focus": "standalone"}
    fields.update(over)
    return IntentResult(**fields)


# ── the Ask agents as declared ──

def test_the_ask_agents_are_declared_with_their_types_tools_and_tiers():
    assert ASK_AGENTS.names == (ANALYST, ACTIONS)
    assert (ANALYST_SPEC.input_type, ANALYST_SPEC.output_type) == (AgentRequest, AgentResult)
    assert ANALYST_SPEC.read_groups == frozenset({"analytics", "logs"})
    assert ANALYST_SPEC.write_groups == frozenset() and not ANALYST_SPEC.can_write
    assert ACTIONS_SPEC.write_groups == frozenset({"actions"}) and ACTIONS_SPEC.can_write
    assert (ANALYST_SPEC.minimum_tier, ACTIONS_SPEC.minimum_tier) == ("fast", "standard")


def test_every_kind_of_work_has_one_agent_and_unknown_work_only_reads():
    assert {work: ASK_AGENTS.for_work(work).name
            for work in ("lookup", "analysis", "diagnosis", "action", "unknown")} == {
        "lookup": ANALYST, "analysis": ANALYST, "diagnosis": ANALYST, "action": ACTIONS,
        "unknown": ANALYST}
    assert not ASK_AGENTS.for_work("unknown").can_write


def test_every_ask_agent_names_a_profile_that_exists():
    for name in ASK_AGENTS.names:
        assert ASK_AGENTS.get(name).profile in profile_names()


# ── the rules checked when a registry is built ──

def test_two_agents_with_one_name_are_refused():
    with pytest.raises(RegistryError, match="twice"):
        AgentRegistry.of(ANALYST_SPEC, replace(ACTIONS_SPEC, name=ANALYST))


def test_a_kind_of_work_with_no_agent_or_two_agents_is_refused():
    with pytest.raises(RegistryError, match="no agent answers .*action"):
        AgentRegistry.of(ANALYST_SPEC)
    second_reader = replace(ANALYST_SPEC, name="second", works=frozenset({"lookup"}))
    with pytest.raises(RegistryError, match="lookup.* two agents"):
        AgentRegistry.of(ANALYST_SPEC, ACTIONS_SPEC, second_reader)


def test_an_agent_that_writes_may_answer_only_action_work():
    # so the agent for unknown work, or for any reading work, can never write
    writer = replace(ANALYST_SPEC, write_groups=frozenset({"actions"}))
    with pytest.raises(RegistryError, match="writes, so it may answer only action work"):
        AgentRegistry.of(writer, ACTIONS_SPEC)


def test_a_tier_that_does_not_exist_and_an_unknown_guard_are_refused():
    with pytest.raises(RegistryError, match="tier"):
        AgentRegistry.of(replace(ANALYST_SPEC, minimum_tier="huge"), ACTIONS_SPEC)
    with pytest.raises(RegistryError, match="guard"):
        AgentRegistry.of(replace(ANALYST_SPEC, added_guards=("make_it_up",)), ACTIONS_SPEC)


def test_a_group_both_read_and_written_is_refused():
    with pytest.raises(RegistryError, match="both reads and writes"):
        AgentRegistry.of(ANALYST_SPEC, replace(ACTIONS_SPEC, read_groups=frozenset({"actions"})))


# ── handing a result on (used by the orchestrator, chunk H) ──

def test_a_result_is_handed_on_only_to_an_agent_that_takes_its_type():
    class Facts:
        pass

    worker = AgentSpec(name="stock", job="Find the week's stock facts.", profile="analytics",
                       input_type=AgentRequest, output_type=Facts,
                       read_groups=frozenset({"analytics"}), works=frozenset())
    review = AgentSpec(name="review", job="Write the brief from the facts.", profile="analytics",
                       input_type=Handoff[Facts], output_type=AgentResult, works=frozenset())
    registry = AgentRegistry.of(ANALYST_SPEC, ACTIONS_SPEC, worker, review)
    assert registry.can_hand_off("stock", "review")
    # chunk 408 review: a later stage is given a Handoff, so a bare Facts declaration is wrong
    bare = replace(review, name="bare_review", input_type=Facts)
    assert not AgentRegistry.of(ANALYST_SPEC, ACTIONS_SPEC, worker, bare).can_hand_off(
        "stock", "bare_review")
    assert not registry.can_hand_off("review", "stock")
    assert not registry.can_hand_off("analyst", "review")


# ── the run plan reads the registry ──

def test_the_plan_is_unchanged_for_the_ask_agents():
    spec = plan_run(_intent(), is_presentation_on=False)
    assert (spec.agent, spec.tier, spec.tool_groups) == (ANALYST, "fast", frozenset({"analytics"}))
    action = plan_run(_intent(work="action", capabilities=frozenset({"tasks"})),
                      is_presentation_on=False)
    assert (action.agent, action.tier, action.tool_groups) == (
        ACTIONS, "standard", frozenset({"actions"}))


def test_a_new_agent_is_one_declaration_and_the_plan_follows_it():
    # diagnosis gets its own agent on the strong tier, reading only the logs
    investigator = AgentSpec(
        name="investigator", job="Find why something failed.", profile="analytics",
        input_type=AgentRequest, output_type=AgentResult, read_groups=frozenset({"logs"}),
        minimum_tier="strong", works=frozenset({"diagnosis"}))
    analyst = replace(ANALYST_SPEC, works=frozenset({"lookup", "analysis", "unknown"}))
    registry = AgentRegistry.of(analyst, ACTIONS_SPEC, investigator)
    spec = plan_run(_intent(work="diagnosis", capabilities=frozenset({"analytics", "logs"})),
                    is_presentation_on=False, agents=registry)
    assert (spec.agent, spec.tier, spec.tool_groups) == ("investigator", "strong",
                                                         frozenset({"logs"}))
