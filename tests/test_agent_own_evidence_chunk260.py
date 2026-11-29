"""Chunk 260: an answer is checked only against the data calls of its own turn, and the verified
rest of a retry is shown only when that retry made a successful data call itself.

Found on 30 Nov 2026 while testing a replay of earlier turns with their data calls (experiment
E3): a retry that made no data call was partly shown ("The user logged in at 05:00 and logged out
at 15:55. 3 devices were used.", left out 1,001), because the earlier turn's call in the history
was counted as this turn's evidence, and dates, times and small counts are not checked. Today's
history carries no calls, so live answers were not affected; this closes the hole before any
change replays earlier calls.

Pinned here
-----------
    own turn       a data call from an earlier turn in the history is not evidence for this one
    no data        a retry with no successful data call of its own is withheld whole, as before
    evidence       a retry with a successful data call still shows its verified rest
"""
import pytest
from langchain_core.messages import AIMessage, ToolMessage

from app.agent.runtime import grounded
from tests import test_analytics_agent_chunk124 as base
from tests.agent_helpers import analytics_runtime, ask
from tests.golden import plant

CC = base.CC
INVENTED = ("Ongard Prachasuk completed 1,001 transactions yesterday.\n\n"
            "-  The user logged in at 05:00 and logged out at 15:55.\n"
            "-  3 devices were used during the day.")
HISTORY = ({"role": "user", "content": "give me the login statistics of this user Ongard Prachasuk"},
           {"role": "assistant", "content": "Ongard Prachasuk was active across 8 days."})


@pytest.fixture(autouse=True)
async def _tenant():
    await plant.register_analytics_tenant(CC)
    await plant.plant_analytics_facts(CC)
    yield
    await plant.wipe_analytics(CC)


@pytest.fixture
def earlier_calls_in_history(monkeypatch):
    """The history as experiment E3 replayed it: the earlier answer behind its data call."""
    plain = grounded.history_as_messages

    def with_calls(history):
        out = []
        for i, message in enumerate(plain(history)):
            if isinstance(message, AIMessage):
                out.append(AIMessage(content="", tool_calls=[{"id": f"p{i}", "name": "wms_activity",
                                                             "args": {"user": "OPRACHASUK", "days": 10}}]))
                out.append(ToolMessage(content='{"note": "result of an earlier turn, not shown"}',
                                       tool_call_id=f"p{i}"))
            out.append(message)
        return out

    monkeypatch.setattr(grounded, "history_as_messages", with_calls)


def _draft() -> AIMessage:
    return AIMessage(content=INVENTED)


async def test_a_retry_with_only_an_earlier_turns_call_behind_it_is_withheld_whole(earlier_calls_in_history):
    # the reproduction of 30 Nov: two drafts, neither reads data, the history holds a call
    model = base._scripted(_draft(), _draft())
    result = await ask(analytics_runtime(CC, model=model), "and yesterday?", list(HISTORY))
    assert result["stop_reason"] == "withheld"
    assert "05:00" not in result["answer"] and "3 devices" not in result["answer"]
    assert result["tool_calls"] == []


async def test_a_retry_with_no_data_call_is_withheld_whole_with_a_plain_history():
    model = base._scripted(_draft(), _draft())
    result = await ask(analytics_runtime(CC, model=model), "and yesterday?", list(HISTORY))
    assert result["stop_reason"] == "withheld"
    assert "05:00" not in result["answer"] and "3 devices" not in result["answer"]


async def test_a_retry_with_its_own_data_call_still_shows_the_verified_rest(earlier_calls_in_history):
    def data_call() -> AIMessage:
        return AIMessage(content="", tool_calls=[{"id": "c1", "name": "aggregate_releases", "args": {
            "group_by": ["item_number"], "where": ["shortfall<0"], **plant.window()}}])

    def text() -> AIMessage:
        return AIMessage(content="Two items were short: 100230 by 10 units and 104568 by 1.\n\n"
                                 "Overall 2,000 units were short.")

    model = base._scripted(data_call(), text(), data_call(), text())
    result = await ask(analytics_runtime(CC, model=model), "which products were short?", list(HISTORY))
    assert result["stop_reason"] == "end_turn" and result["withheld_figures"] == ["2,000"]
    assert result["answer"].startswith("Two items were short: 100230 by 10 units and 104568 by 1.")
    assert "Left out, because it could not be verified against the data: 2,000." in result["answer"]
