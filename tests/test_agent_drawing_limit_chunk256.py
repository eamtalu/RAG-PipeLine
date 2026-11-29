"""Chunk 256 (agent phase A, slice 1): a drawing tool cannot loop.

Found live on 27 Nov 2026: a routine asked for a 30-column table, `show_table` refused it (12
columns at most), and the model tried again nine times, about 10 s each, until the run's 120 s
were gone. A drawing tool is useful a small number of times per answer, so it now says how many;
past that the call is not run, and a model that still insists ends its tool loop with what it has.

Pinned here
-----------
    the limit      a spec may carry max_calls_per_run; the presentation tools carry 2
    past it        the next call is not run and answers with one line to stop
    once more      a further call ends the tool loop
    data tools     have no limit, and a data read lets the model draw again: it was working,
                   not redrawing; the run's limit on tool rounds still applies to it
    per draft      a new draft starts counting again
    the answer     a run stopped this way ends normally, keeps what was drawn, and says so on its trace
"""
import json

import pytest
from langchain_core.messages import AIMessage

from app.agent.capabilities.registry import ToolLoopStopped, ToolRegistry
from app.agent.capabilities.spec import Namespace, ToolSpec
from app.agent.gateway import run_request
from app.agent.profiles import load_profile
from app.agent.runtime.grounded import GroundedAgent
from app.agent.runtime.trace import RunTrace
from app.services.analytics_agent.namespaces import presentation_namespace
from tests.agent_helpers import request_for, tool_registry
from tests.golden import plant
from tests.test_analytics_agent_chunk124 import ScriptedModel

CC = "test_chunk256"


def _registry(ran: list[str]) -> ToolRegistry:
    async def run(context, request, name, args):
        ran.append(name)
        return json.dumps({"ok": name})

    schema = {"type": "object", "properties": {}}
    return ToolRegistry([Namespace(name="t", runner=run, specs=(
        ToolSpec("t", "draw", "draws", schema, max_calls_per_run=2),
        ToolSpec("t", "read", "reads", schema)))])


async def _call(tools, name: str) -> str:
    tool = next(t for t in tools.tools if t.name == name)
    return await tool.ainvoke({})


async def test_past_its_limit_a_drawing_call_is_not_run_and_a_further_one_ends_the_loop():
    ran: list[str] = []
    request = request_for(CC, "q")
    trace = RunTrace()
    tools = _registry(ran).bind(None, request, ("t",), trace=trace)
    assert json.loads(await _call(tools, "draw")) == {"ok": "draw"}
    assert json.loads(await _call(tools, "draw")) == {"ok": "draw"}
    # the third is answered without running the tool, in the words a refused drawing call uses
    third = await _call(tools, "draw")
    assert third.startswith('{"problems"') and "already" in third and ran == ["draw", "draw"]
    with pytest.raises(ToolLoopStopped):
        await _call(tools, "draw")
    assert ran == ["draw", "draw"]
    # a new draft counts from nothing
    tools.start_draft()
    assert json.loads(await _call(tools, "draw")) == {"ok": "draw"}


async def test_a_data_read_is_never_limited_and_lets_the_model_draw_again():
    """A model that reads new data was working, not redrawing: what it read may be drawn. The
    run's own limit on tool rounds still ends a model that reads and draws for ever."""
    ran: list[str] = []
    tools = _registry(ran).bind(None, request_for(CC, "q"), ("t",), trace=RunTrace())
    for _ in range(4):
        await _call(tools, "draw")
        await _call(tools, "draw")
        for _ in range(3):
            await _call(tools, "read")
    assert ran.count("draw") == 8 and ran.count("read") == 12


def test_the_presentation_tools_carry_the_limit_and_data_tools_do_not():
    limits = {s.name: s.max_calls_per_run for s in presentation_namespace(True).specs}
    assert limits and set(limits.values()) == {2}
    offered = tool_registry().offered(load_profile("analytics").namespaces)
    assert all(s.max_calls_per_run is None for s in offered if s.namespace in ("analytics", "logs"))


@pytest.fixture
async def _planted():
    await plant.register_analytics_tenant(CC)
    await plant.plant_analytics_facts(CC)
    yield
    await plant.wipe_analytics(CC)


async def test_a_run_that_keeps_drawing_the_same_table_ends_with_what_it_has(_planted):
    def table(n: int) -> AIMessage:
        # refused every time, as on 27 Nov: more columns than a table may have
        return AIMessage(content="", tool_calls=[{"id": f"t{n}", "name": "show_table", "args": {
            "title": "Releases", "columns": [f"c{i}" for i in range(13 + n % 2)], "rows": []}}])

    model = ScriptedModel(seen=[], script=[
        AIMessage(content="", tool_calls=[{"id": "d1", "name": "aggregate_releases",
                                           "args": {"group_by": ["item_number"], **plant.window()}}]),
        *[table(n) for n in range(9)],
        AIMessage(content="never reached"),
    ])
    runtime = GroundedAgent(CC, profile=load_profile("analytics"), registry=tool_registry(), model=model)
    result = await run_request(request_for(CC, "releases per item"), runtime=runtime)
    # two real tries, one answered with "stop", the fourth ends the loop: four of the nine
    assert [t.tool for t in result.tool_calls].count("show_table") == 3, "two tries and the one told to stop"
    assert len(model.script) == 6, "the model was not asked again after the loop was stopped"
    assert result.stop_reason == "end_turn" and result.answer.strip()
    assert "never reached" not in result.answer
    assert any(e["kind"] == "drawing_loop_stopped" for e in result.trace.events)
    # the model wrote nothing, so the answer says what happened, with no figure of its own, and
    # nothing is drawn from the calls that were refused or never ran
    assert result.answer.startswith(GroundedAgent.STOPPED_DRAWING)
    assert not any(ch.isdigit() for ch in GroundedAgent.STOPPED_DRAWING)
    assert all(b["type"] != "table" for b in result.blocks), "a refused table is not drawn"
    assert not result.withheld_figures


async def test_a_stopped_run_keeps_the_answer_the_model_had_already_written(_planted):
    """On 28 Nov the model wrote its findings beside its first drawing call; a stop afterwards
    must keep those words, checked against the data like any answer."""
    model = ScriptedModel(seen=[], script=[
        AIMessage(content="", tool_calls=[{"id": "d1", "name": "aggregate_releases",
                                           "args": {"group_by": ["item_number"], **plant.window()}}]),
        AIMessage(content="Two items had releases in the period.", tool_calls=[{
            "id": "t0", "name": "show_table", "args": {"title": "x", "columns": ["a"] * 13, "rows": []}}]),
        *[AIMessage(content="", tool_calls=[{"id": f"t{n}", "name": "show_table", "args": {
            "title": "x", "columns": ["a"] * 13, "rows": []}}]) for n in range(1, 6)],
    ])
    runtime = GroundedAgent(CC, profile=load_profile("analytics"), registry=tool_registry(), model=model)
    result = await run_request(request_for(CC, "releases per item"), runtime=runtime)
    assert result.stop_reason == "end_turn"
    assert "Two items had releases in the period." in result.answer
    assert GroundedAgent.STOPPED_DRAWING not in result.answer


async def test_a_run_that_draws_twice_is_untouched(_planted):
    model = ScriptedModel(seen=[], script=[
        AIMessage(content="", tool_calls=[{"id": "d1", "name": "aggregate_releases",
                                           "args": {"group_by": ["item_number"], **plant.window()}}]),
        AIMessage(content="", tool_calls=[{"id": "t1", "name": "show_table", "args": {
            "title": "x", "columns": ["a"] * 13, "rows": []}}]),
        AIMessage(content="", tool_calls=[{"id": "t2", "name": "show_table", "args": {
            "title": "Items", "columns": ["Item"], "rows": [["100230"]]}}]),
        AIMessage(content="The items are listed in the table."),
    ])
    runtime = GroundedAgent(CC, profile=load_profile("analytics"), registry=tool_registry(), model=model)
    result = await run_request(request_for(CC, "releases per item"), runtime=runtime)
    assert result.stop_reason == "end_turn" and not model.script
    assert [b["type"] for b in result.blocks if b["type"] == "table"] == ["table"]
    assert not result.trace.events
