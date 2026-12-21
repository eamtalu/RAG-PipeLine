"""Chunk 398: Gate 1 acceptance gaps found when the design's tests were matched to real ones.

Design test 22: when the typed reply to a clarification makes the classifier fail again, the
person gets the plain request to rephrase: no second card, no tool call, no answer model.
"""

from langchain_core.messages import AIMessage

from app.agent.gateway import replies
from tests.test_agent_clarification_card_chunk386 import MemoryChoices, _ask
from tests.test_agent_intent_shadow_chunk373 import SMALL, clean  # noqa: F401
from tests.test_analytics_agent_chunk124 import ScriptedModel

# ── design test 22 ──────────────────────────────────────────────────────────


async def test_a_typed_reply_to_a_card_that_fails_the_classifier_gets_the_plain_request(monkeypatch):
    failing = ScriptedModel(script=[AIMessage(content="It is a lookup.")], seen=[])
    choices = MemoryChoices()
    result, asked, row = await _ask(
        monkeypatch, classifier=failing, choices=choices, question="the first one",
        is_clarification_reply=True, site_id="BRI", asked_text="the first one")
    assert result.answer == replies.REPHRASE
    assert asked == [SMALL]  # the classifier only: no answer model was built
    assert not result.blocks and not result.tool_calls and choices.opened == []
    assert row["outcome"] == "clarified"
