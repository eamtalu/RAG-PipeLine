"""Chunk 258: an instruction a tool result gives the model never reaches the person.

Found live on 29 Nov 2026 at 17:12, the first run of "logins per user per day for the last
month for company 915" after the restart: the answer ended with the sentence `wms_activity`
adds to a grid's result ("The heat map of this grid is drawn for you ...") copied word for word.
"""
from langchain_core.messages import AIMessage

from app.agent.presentation.written_calls import strip_instruction_echoes
from app.services.analytics_agent.activity_tools import DRAWN_FOR_YOU
from tests import test_analytics_agent_chunk124 as base
from tests.agent_helpers import analytics_runtime, ask
from tests.golden import plant

ANSWER = "Across 29 days, 24 users were active."


def test_the_instruction_is_taken_out_whole_or_sentence_by_sentence():
    assert strip_instruction_echoes(f"{ANSWER}\n\n{DRAWN_FOR_YOU}\n\nLeft out: 43.") == f"{ANSWER}\n\nLeft out: 43."
    first, second = DRAWN_FOR_YOU.split(". ", 1)
    assert strip_instruction_echoes(f"{ANSWER} {first}.") == ANSWER
    assert strip_instruction_echoes(f"{second}\n{ANSWER}") == ANSWER
    # an answer that merely mentions the heat map keeps its words
    assert strip_instruction_echoes("The heat map shows a quiet Sunday.") == "The heat map shows a quiet Sunday."


async def test_a_run_whose_model_copies_the_instruction_shows_the_answer_without_it():
    cc = base.CC
    await plant.register_analytics_tenant(cc)
    try:
        model = base._scripted(
            AIMessage(content="", tool_calls=[{"id": "w1", "name": "wms_activity",
                                               "args": {"grain": "day", "by": "user", "days": 7}}]),
            AIMessage(content=f"Logins per user per day are in the grid.\n\n{DRAWN_FOR_YOU}"))
        result = await ask(analytics_runtime(cc, model=model), "logins per user per day this week")
        assert result["stop_reason"] == "end_turn"
        assert "drawn for you" not in result["answer"] and "show_table" not in result["answer"]
        assert result["answer"].startswith("Logins per user per day are in the grid.")
    finally:
        await plant.wipe_analytics(cc)
