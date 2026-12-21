"""Chunk 384: a tool the person may not use is never shown to the model.

A tool may name the permission it needs. The channel puts the person's current permissions on
the request, and in a planned run the registry leaves out every tool whose permission the
person lacks, before the model sees anything. A run without a plan (routing off) is unchanged. The names left out are kept, so the gateway can tell "you may not do
that" from "nothing can do that". The check inside each tool stays as the boundary.
"""

from app.agent.capabilities.registry import ToolRegistry
from app.agent.capabilities.spec import Namespace, ToolSpec
from app.agent.contracts import ToolPlan
from tests.agent_helpers import context_for, request_for, tool_registry
from tests.test_agent_tool_registry_chunk163 import SpyRunner
from tests.test_analytics_agent_chunk124 import CC

SCHEMA = {"type": "object", "properties": {}}


def _spec(name: str, needs: str | None = None) -> ToolSpec:
    return ToolSpec(namespace="actions", name=name, description=name, input_schema=SCHEMA,
                    needs=needs)


def _registry() -> ToolRegistry:
    read = Namespace(name="analytics", runner=SpyRunner(), specs=(
        ToolSpec(namespace="analytics", name="aggregate_releases", description="d",
                 input_schema=SCHEMA),))
    write = Namespace(name="actions", runner=SpyRunner(), specs=(
        _spec("propose_reminder", "ask"), _spec("propose_create_user", "manage_users"),
        _spec("watch_now")))
    return ToolRegistry([read, write])


EVERY_GROUP = ToolPlan(groups=frozenset({"analytics", "actions"}))


def _bound(permissions, plan: ToolPlan | None = EVERY_GROUP):
    request = request_for(CC, allowed_permissions=permissions, tool_plan=plan)
    return _registry().bind(context_for(CC), request, ("analytics", "actions"))


def _names(bound) -> list[str]:
    return [tool.name for tool in bound.tools]


def test_a_tool_whose_permission_the_person_lacks_is_not_shown():
    bound = _bound(frozenset({"ask"}))
    assert _names(bound) == ["aggregate_releases", "propose_reminder", "watch_now"]
    assert bound.withheld == ("propose_create_user",)


def test_a_person_with_the_permission_is_shown_the_tool():
    bound = _bound(frozenset({"ask", "manage_users"}))
    assert "propose_create_user" in _names(bound) and bound.withheld == ()


def test_a_tool_that_names_no_permission_is_always_shown():
    assert "watch_now" in _names(_bound(frozenset()))
    assert "aggregate_releases" in _names(_bound(frozenset()))


def test_a_planned_run_without_known_permissions_shows_no_tool_that_needs_one():
    # the caller's permissions are missing: a planned run fails closed, so a restricted tool
    # never reaches the model on the strength of "we could not tell"
    bound = _bound(None)
    assert _names(bound) == ["aggregate_releases", "watch_now"]
    assert bound.withheld == ("propose_reminder", "propose_create_user")


def test_a_run_without_a_plan_is_bound_as_it_always_was_whatever_the_permissions():
    # routing off: no plan, so nothing is hidden and the tool's own refusal answers, as today
    bound = _bound(frozenset(), None)
    assert len(bound.tools) == 4 and bound.withheld == ()


def test_only_tools_the_plan_kept_are_reported_as_withheld():
    # the plan already left the write group out, so its tools are not "refused": they were
    # never wanted for this run
    bound = _bound(frozenset(), ToolPlan(groups=frozenset({"analytics"})))
    assert _names(bound) == ["aggregate_releases"] and bound.withheld == ()


def test_a_command_whose_tool_the_person_may_not_use_binds_nothing_of_that_group():
    plan = ToolPlan(groups=frozenset({"actions"}), command_tool="propose_create_user")
    bound = _bound(frozenset({"ask"}), plan)
    assert _names(bound) == [] and bound.withheld == ("propose_create_user",)


def test_the_real_action_tools_name_the_permission_their_action_needs():
    from app.services.ask import actions

    specs = {spec.name: spec for spec in tool_registry().offered(("actions",))}
    for action in actions.ACTIONS:
        tool = action.tool_name if action.mode == actions.REAL else actions.DEMO_TOOL
        assert specs[tool].needs == action.capability, tool
    assert specs["propose_reminder"].needs == "ask"
    assert specs["propose_create_user"].needs == "manage_users"


def test_the_real_registry_hides_user_management_from_someone_who_may_only_ask():
    from app.agent.profiles import load_profile

    profile = load_profile("analytics")
    request = request_for(CC, allowed_permissions=frozenset({"ask"}),
                          tool_plan=ToolPlan(groups=frozenset(profile.namespaces)))
    bound = tool_registry().bind(context_for(CC), request, profile.namespaces)
    names = {tool.name for tool in bound.tools}
    assert "propose_reminder" in names and "propose_create_user" not in names
    assert "propose_create_user" in bound.withheld
