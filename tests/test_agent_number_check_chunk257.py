"""Chunk 257 (agent phase A, slice 2): a failed number check costs one more model call, not a
whole second run, and what was verified is shown.

Found live: on 28 Nov 2026 an answer was ready after 15 s, one figure could not be verified, the
draft was thrown away and every data tool ran again: 97 s. On 23 Nov a routine lost its whole
table because one figure, "34", could not be verified after the second try.

The owner's rule (29 Nov 2026): accuracy may only stay the same or improve. So nothing here
shows a figure the check does not verify; it shows more of what is verified.

Pinned here
-----------
    continues      after an unverified figure the model rewrites from the data it already has;
                   no data tool runs again unless the model asks for one
    discarded      what the first draft drew is not drawn; its data results stay as evidence
    verified rest  a second draft that still has an unverified figure keeps its verified
                   sentences and blocks, and names what was left out
    nothing left   when nothing verified remains the answer is withheld, as before
    invented       a draft with figures and no data call at all still starts again from nothing
"""
import pytest
from langchain_core.messages import AIMessage

from app.agent.presentation import evidence
from tests import test_analytics_agent_chunk124 as base
from tests.agent_helpers import analytics_runtime, ask
from tests.golden import plant

CC = base.CC
SHORT = {"id": "c1", "name": "aggregate_releases",
         "args": {"group_by": ["item_number"], "where": ["shortfall<0"]}}
GOOD = "Two items were short: 100230 by 10 units and 104568 by 1."
INVENTED = "Overall 2,000 units were short."


@pytest.fixture(autouse=True)
async def _tenant():
    await plant.register_analytics_tenant(CC)
    await plant.plant_analytics_facts(CC)
    yield
    await plant.wipe_analytics(CC)


def _data_call() -> AIMessage:
    return AIMessage(content="", tool_calls=[{**SHORT, "args": {**SHORT["args"], **plant.window()}}])


async def test_after_an_unverified_figure_the_model_rewrites_from_the_data_it_already_has():
    model = base._scripted(_data_call(), AIMessage(content=f"{GOOD} {INVENTED}"), AIMessage(content=GOOD))
    result = await ask(analytics_runtime(CC, model=model), "which products were short?")
    assert result["stop_reason"] == "end_turn" and result["retries"] == 1
    assert result["answer"].startswith(GOOD) and "2,000" not in result["answer"]
    # one data read in the whole run, and the rewrite saw its result
    assert [t["tool"] for t in result["tool_calls"]] == ["aggregate_releases"]
    assert not model.script
    assert "ToolMessage" in model.seen[-1], "the second draft continued the same conversation"
    assert not result["withheld_figures"]


async def test_what_the_first_draft_drew_is_not_drawn_when_the_rewrite_draws_nothing():
    bad_findings = AIMessage(content="", tool_calls=[{"id": "f1", "name": "state_findings", "args": {
        "findings": ["2,000 units were short overall"]}}])
    model = base._scripted(_data_call(), bad_findings, AIMessage(content=f"{GOOD} {INVENTED}"),
                           AIMessage(content=GOOD))
    result = await ask(analytics_runtime(CC, model=model), "which products were short?")
    assert result["stop_reason"] == "end_turn" and "2,000" not in result["answer"]
    assert all(b["type"] != "findings" for b in result["blocks"])


async def test_a_second_draft_keeps_its_verified_sentences_and_names_what_was_left_out():
    # a real model writes a new message each time; one object used twice would be taken by the
    # graph for the same message and replace the first
    def again() -> AIMessage:
        return AIMessage(content=f"{GOOD}\n\n{INVENTED}")

    model = base._scripted(_data_call(), again(), again())
    result = await ask(analytics_runtime(CC, model=model), "which products were short?")
    assert result["stop_reason"] == "end_turn" and result["retries"] == 1
    assert result["answer"].startswith(GOOD)
    assert INVENTED not in result["answer"]
    assert "Left out, because it could not be verified against the data: 2,000." in result["answer"]
    assert result["withheld_figures"] == ["2,000"]


async def test_a_second_draft_keeps_a_verified_table_and_drops_a_block_with_an_unverified_figure():
    table = AIMessage(content="", tool_calls=[{"id": "t1", "name": "show_table", "args": {
        "title": "Short items", "columns": ["Item", "Short by"], "rows": [["100230", "10"], ["104568", "1"]]}}])
    findings = AIMessage(content="", tool_calls=[{"id": "f1", "name": "state_findings", "args": {
        "findings": ["2,000 units were short overall"]}}])
    def text() -> AIMessage:
        return AIMessage(content=f"{GOOD}\n\n{INVENTED}")

    model = base._scripted(_data_call(), text(), table, findings, text())
    result = await ask(analytics_runtime(CC, model=model), "which products were short?")
    kinds = [b["type"] for b in result["blocks"]]
    assert "table" in kinds and "findings" not in kinds
    assert result["stop_reason"] == "end_turn" and result["withheld_figures"] == ["2,000"]


async def test_when_nothing_verified_remains_the_answer_is_withheld_as_before():
    model = base._scripted(_data_call(), AIMessage(content=INVENTED), AIMessage(content=INVENTED))
    result = await ask(analytics_runtime(CC, model=model), "which products were short?")
    assert result["stop_reason"] == "withheld" and result["withheld_figures"] == ["2,000"]
    assert result["answer"].startswith("I could not verify these figures")


def test_the_verified_part_keeps_whole_sentences_and_bullets_and_never_an_unverified_figure():
    results = ['{"rows": [{"item": "100230", "shortfall": "-10"}, {"item": "104568", "shortfall": "-1"}]}']
    text = ("Two items were short.\n\n- 100230 was short by 10.\n- 104568 was short by 1.\n"
            "- Together 2,000 units were short.\n\nThat is 45 units. Ask me for the rows.")
    kept = evidence.verified_part(text, results)
    assert kept == ("Two items were short.\n\n- 100230 was short by 10.\n- 104568 was short by 1.\n\n"
                    "Ask me for the rows.")
    assert evidence.ungrounded(kept, results) == []
    # a table is kept whole or not at all, so a row never loses its neighbours
    table = "| item | short |\n|---|---|\n| 100230 | 10 |\n| 104568 | 99 |"
    assert evidence.verified_part(f"Short items:\n\n{table}", results) == "Short items:"
    assert evidence.verified_part("", results) == ""
