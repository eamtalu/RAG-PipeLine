"""Chunk 383: the plan proposes tool groups; the registry decides the exact tools a model sees.

A `ToolPlan` on the request narrows a run to the planned groups, always inside the groups the
agent's profile has, and narrows a command to its one tool. Nothing the plan names can add a
tool the profile does not have. Without a plan a run is bound exactly as before.
"""

import pytest

from app.agent.capabilities.registry import ToolRegistry
from app.agent.capabilities.spec import Namespace, ToolSpec
from app.agent.contracts import ToolPlan
from app.agent.intent.decision import IntentResult
from app.agent.orchestration.run_plan import ACTIONS, ANSWER, plan_run, tool_plan_of
from tests.agent_helpers import context_for, request_for
from tests.test_agent_tool_registry_chunk163 import SpyRunner
from tests.test_analytics_agent_chunk124 import CC

SCHEMA = {"type": "object", "properties": {}}


def _namespace(name: str, *tools: str) -> Namespace:
    specs = tuple(ToolSpec(namespace=name, name=tool, description=tool, input_schema=SCHEMA)
                  for tool in tools)
    return Namespace(name=name, specs=specs, runner=SpyRunner())


def _registry() -> ToolRegistry:
    return ToolRegistry([
        _namespace("logs", "search_transactions"),
        _namespace("analytics", "aggregate_releases", "list_releases"),
        _namespace("presentation", "show_table"),
        _namespace("actions", "propose_reminder", "propose_schedule", "watch_now"),
    ])


PROFILE = ("logs", "analytics", "presentation", "actions")


def _names(plan: ToolPlan | None, selected=PROFILE) -> list[str]:
    tools = _registry().bind(context_for(CC), request_for(CC, tool_plan=plan), selected).tools
    return [tool.name for tool in tools]


# ── binding ─────────────────────────────────────────────────────────────────


def test_without_a_plan_every_tool_of_the_profile_is_bound_as_before():
    assert _names(None) == ["search_transactions", "aggregate_releases", "list_releases",
                            "show_table", "propose_reminder", "propose_schedule", "watch_now"]


def test_a_plan_binds_only_its_groups_in_the_profiles_order():
    plan = ToolPlan(groups=frozenset({"presentation", "analytics"}))
    assert _names(plan) == ["aggregate_releases", "list_releases", "show_table"]


def test_a_plan_can_never_add_a_group_the_profile_does_not_have():
    plan = ToolPlan(groups=frozenset({"analytics", "actions"}))
    assert _names(plan, selected=("logs", "analytics")) == ["aggregate_releases", "list_releases"]


def test_a_command_sees_its_own_tool_and_no_other_tool_of_that_group():
    plan = ToolPlan(groups=frozenset({"analytics", "actions"}), command_tool="propose_reminder")
    assert _names(plan) == ["aggregate_releases", "list_releases", "propose_reminder"]


def test_a_commands_tool_outside_the_planned_groups_is_not_offered():
    plan = ToolPlan(groups=frozenset({"analytics"}), command_tool="propose_reminder")
    assert _names(plan) == ["aggregate_releases", "list_releases"]


def test_a_plan_with_no_group_binds_no_tool():
    assert _names(ToolPlan(groups=frozenset())) == []


def test_the_text_for_the_model_covers_only_the_bound_groups():
    registry = ToolRegistry([
        Namespace(name="logs", specs=_namespace("logs", "a").specs, runner=SpyRunner(),
                  tool_text="LOG TEXT"),
        Namespace(name="analytics", specs=_namespace("analytics", "b").specs, runner=SpyRunner(),
                  tool_text="ANALYTICS TEXT"),
    ])
    bound = registry.bind(context_for(CC),
                          request_for(CC, tool_plan=ToolPlan(groups=frozenset({"analytics"}))),
                          ("logs", "analytics"))
    assert bound.tool_text == "ANALYTICS TEXT"


# ── from the run plan ───────────────────────────────────────────────────────


def _intent(**over) -> IntentResult:
    fields = {"scope": "in_scope", "work": "lookup", "capabilities": frozenset({"analytics"}),
              "focus": "standalone"}
    fields.update(over)
    return IntentResult(**fields)


def test_an_allowed_command_carries_its_exact_tool_into_the_plan():
    # /remind-me, scored as a lookup with tasks low: still the reminder tool, and only that one
    spec = plan_run(_intent(work="action", work_override="action", capabilities=frozenset()),
                    is_presentation_on=False, command_tool="propose_reminder")
    assert (spec.outcome, spec.agent, spec.command_tool) == (ANSWER, ACTIONS, "propose_reminder")
    assert tool_plan_of(spec) == ToolPlan(groups=frozenset({"actions"}),
                                          command_tool="propose_reminder")


def test_an_action_without_a_command_gets_its_group_and_no_single_tool():
    spec = plan_run(_intent(work="action", capabilities=frozenset({"analytics", "tasks"})),
                    is_presentation_on=False)
    assert tool_plan_of(spec) == ToolPlan(groups=frozenset({"analytics", "actions"}))


def test_a_command_tool_is_ignored_for_work_that_is_not_the_command():
    # only the rule layer's override makes a run "the command"; a tool name alone grants nothing
    spec = plan_run(_intent(work="lookup"), is_presentation_on=False,
                    command_tool="propose_reminder")
    assert spec.command_tool is None and "actions" not in spec.tool_groups


def test_an_outcome_that_is_not_an_answer_has_an_empty_tool_plan():
    spec = plan_run(_intent(scope="out_of_scope"), is_presentation_on=True)
    assert tool_plan_of(spec) == ToolPlan(groups=frozenset())


def test_the_real_registry_narrows_the_analytics_profile(monkeypatch):
    from app.agent.profiles import load_profile
    from tests.agent_helpers import tool_registry

    profile = load_profile("analytics")
    plan = ToolPlan(groups=frozenset({"logs"}))
    bound = tool_registry().bind(context_for(CC), request_for(CC, tool_plan=plan),
                                 profile.namespaces)
    names = {tool.name for tool in bound.tools}
    assert "search_transactions" in names and "aggregate_releases" not in names
