"""Chunk 259: when a data result says its heat map is already drawn, a table or a chart of the same
data is refused at once (the owner's decision of 29 Nov 2026, "q1 a").

Found on 29 Nov 2026: with the heat map hint in the result (chunk 257), one run in three of
"logins per user per day for the last month" still tried show_table twice, about 20 s each, and
took 66 s. Other questions keep the two tries of chunk 256.

Pinned here
-----------
    refused        after a result with drawn_for_you, show_table, show_chart and chart_from_data are
                   answered "already drawn" without running; one more such call ends the loop
    only then      after a data read without the marker, the two tries of chunk 256 apply again
    not refused    key figures, findings and follow-ups are never refused by this rule
    the answer     the heat map is shown, no table block, and the answer is the model's own words
"""
import json

import pytest
from langchain_core.messages import AIMessage

from app.agent.capabilities.registry import ALREADY_DRAWN_MARKER, ToolLoopStopped, ToolRegistry
from app.agent.capabilities.spec import Namespace, ToolSpec
from app.agent.runtime.trace import RunTrace
from app.services.analytics_agent.namespaces import presentation_namespace
from tests import test_analytics_agent_chunk124 as base
from tests.agent_helpers import analytics_runtime, ask, request_for
from tests.golden import plant

CC = "test_chunk259"


def _registry(ran: list[str], read_result: dict) -> ToolRegistry:
    async def run(context, request, name, args):
        ran.append(name)
        return json.dumps(read_result if name.startswith("read") else {"ok": name})

    schema = {"type": "object", "properties": {}}
    return ToolRegistry([Namespace(name="t", runner=run, specs=(
        ToolSpec("t", "table", "draws a table", schema, max_calls_per_run=2, refused_when_already_drawn=True),
        ToolSpec("t", "findings", "states findings", schema, max_calls_per_run=2),
        ToolSpec("t", "read", "reads", schema)))])


async def _call(tools, name: str) -> str:
    return await next(t for t in tools.tools if t.name == name).ainvoke({})


async def test_after_a_result_whose_heat_map_is_drawn_a_table_is_refused_at_once():
    ran: list[str] = []
    tools = _registry(ran, {"rows": [], "drawn_for_you": "the heat map is drawn"}).bind(
        None, request_for(CC, "q"), ("t",), trace=RunTrace())
    await _call(tools, "read")
    refused = json.loads(await _call(tools, "table"))
    assert "already drawn" in refused["problems"][0] and ran == ["read"]
    assert not any(ch.isdigit() for ch in refused["problems"][0])
    with pytest.raises(ToolLoopStopped):
        await _call(tools, "table")
    # findings are not a redraw of the grid, so the rule leaves them alone
    assert json.loads(await _call(tools, "findings")) == {"ok": "findings"}


async def test_after_a_result_without_the_marker_the_two_tries_apply_again():
    ran: list[str] = []
    tools = _registry(ran, {"rows": []}).bind(None, request_for(CC, "q"), ("t",), trace=RunTrace())
    await _call(tools, "read")
    assert json.loads(await _call(tools, "table")) == {"ok": "table"}
    assert json.loads(await _call(tools, "table")) == {"ok": "table"}
    assert ran == ["read", "table", "table"]


def test_the_tables_and_charts_carry_the_rule_and_the_other_drawing_tools_do_not():
    rule = {s.name: s.refused_when_already_drawn for s in presentation_namespace(True).specs}
    assert {n for n, on in rule.items() if on} == {"show_table", "show_chart", "chart_from_data"}
    assert ALREADY_DRAWN_MARKER == '"drawn_for_you"'


@pytest.fixture
async def _tenant():
    await plant.register_analytics_tenant(CC)
    # the golden questions' week: three people active on handhelds, so the grid has rows
    await plant.plant_analytics(CC, week=True)
    yield
    await plant.wipe_analytics(CC)


async def test_a_run_that_tries_a_table_over_the_heat_map_answers_without_it(_tenant):
    model = base._scripted(
        AIMessage(content="", tool_calls=[{"id": "w1", "name": "wms_activity",
                                           "args": {"grain": "day", "by": "user",
                                                    "start": "2026-09-11", "end": "2026-09-18"}}]),
        AIMessage(content="", tool_calls=[{"id": "t1", "name": "show_table", "args": {
            "title": "Logins", "columns": ["User"], "rows": [["UA"]]}}]),
        AIMessage(content="The grid shows each person's logins per day."))
    result = await ask(analytics_runtime(CC, model=model), "logins per user per day this week")
    assert result["stop_reason"] == "end_turn" and not model.script
    assert result["answer"].startswith("The grid shows each person's logins per day.")
    kinds = [b["type"] for b in result["blocks"]]
    assert "heatmap" in kinds and "table" not in kinds
    assert [t["tool"] for t in result["tool_calls"]] == ["wms_activity", "show_table"]
