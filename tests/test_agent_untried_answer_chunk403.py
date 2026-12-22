"""Chunk 403: a planned data question is not given up on before a tool was tried.

Seen on dev, 22 December 2026: "is the stock shorted today" was routed to the fast tier with
the analytics tools, and the model answered "I could not get that." without calling any tool.
The profile allows that sentence only after a data call failed. A planned run whose tools read
data, and whose draft called no tool at all, is now nudged once to call the tool first.
"""

import dataclasses

from langchain_core.messages import AIMessage

from app.agent.contracts import ToolPlan
from tests.agent_helpers import ask, analytics_runtime
from tests.test_analytics_agent_chunk124 import CC, _scripted, clean  # noqa: F401
from tests.test_agent_model_router_chunk167 import _call

GIVE_UP = AIMessage(content="I could not get that.")
PLAN = ToolPlan(groups=frozenset({"analytics"}))


async def test_a_planned_data_question_answered_without_a_tool_is_drafted_again():
    model = _scripted(GIVE_UP, _call("describe_releases"),
                      AIMessage(content="There are short releases to look at."))
    result = await ask(analytics_runtime(CC, model=model), "are any lines shorted today?",
                       tool_plan=PLAN, allowed_permissions=frozenset({"ask"}))
    assert result["retries"] == 1
    assert [call["tool"] for call in result["tool_calls"]] == ["describe_releases"]
    assert result["answer"] == "There are short releases to look at."


async def test_a_second_untried_draft_is_kept_as_the_honest_answer():
    model = _scripted(GIVE_UP, GIVE_UP)
    result = await ask(analytics_runtime(CC, model=model), "are any lines shorted today?",
                       tool_plan=PLAN, allowed_permissions=frozenset({"ask"}))
    assert result["retries"] == 1 and result["answer"] == "I could not get that."


async def test_without_a_plan_a_draft_without_tools_is_answered_as_before():
    model = _scripted(AIMessage(content="I can help with picks, shorts and deliveries."))
    result = await ask(analytics_runtime(CC, model=model), "what can you do?")
    assert result["retries"] == 0


async def test_a_planned_run_that_reads_no_data_is_not_nudged():
    model = _scripted(AIMessage(content="Fine."))
    plan = ToolPlan(groups=frozenset({"presentation"}))
    result = await ask(analytics_runtime(CC, model=model), "thanks", tool_plan=plan,
                       allowed_permissions=frozenset({"ask"}))
    assert result["retries"] == 0
