"""Chunk 398: Gate 1 acceptance gaps found when the design's tests were matched to real ones.

Design test 22: when the typed reply to a clarification makes the classifier fail again, the
person gets the plain request to rephrase: no second card, no tool call, no answer model.
"""

import pytest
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


# ── design test 24: a failure after a proposed write does not start the run again ────


def _action_runner(monkeypatch) -> list:
    """The action tools answer from a counter, so a second proposal would be seen."""
    from app.services.analytics_agent import namespaces

    proposed: list = []

    async def run_action_tool(db, tenant, actor, site_id, name, args, **kwargs):
        proposed.append(name)
        return '{"ok": true, "text": "Watching route 14."}'

    monkeypatch.setattr(namespaces.action_tools, "run_action_tool", run_action_tool)
    return proposed


async def test_a_provider_failure_after_a_proposed_write_is_not_run_again(monkeypatch, caplog):
    from tests.test_agent_model_router_chunk167 import (
        FALLBACK, PRIMARY, FailingModel, _call, _factory, _run_settings)
    from tests.test_analytics_agent_chunk124 import CC

    proposed = _action_runner(monkeypatch)
    primary = FailingModel(script=[AIMessage(content="in_scope"), _call("watch_now", {"what": "route 14"})],
                           seen=[], fail_at=3)
    fallback = ScriptedModel(script=[AIMessage(content="in_scope"), _call("watch_now", {"what": "route 14"}),
                                     AIMessage(content="Watching it.")], seen=[])
    asked = _factory(monkeypatch, {PRIMARY: primary, FALLBACK: fallback})
    from app.agent.gateway import run_request
    from tests.agent_helpers import analytics_runtime, request_for

    # an honest failure reaches the channel, which tells the person; never a made-up success
    with pytest.raises(RuntimeError, match="503"):
        await run_request(request_for(CC, "watch route 14"), runtime=analytics_runtime(CC),
                          run_settings=_run_settings(fallbacks=(FALLBACK,)))
    assert proposed == ["watch_now"]          # proposed once, never a second time
    assert asked == [PRIMARY]                 # the fallback model was never built


async def test_a_provider_failure_after_only_a_read_still_uses_the_fallback(monkeypatch):
    from tests.test_agent_model_router_chunk167 import (
        FALLBACK, PRIMARY, FailingModel, _call, _factory, _run_settings)
    from tests.test_analytics_agent_chunk124 import CC

    primary = FailingModel(script=[AIMessage(content="in_scope"), _call("describe_releases")],
                           seen=[], fail_at=3)
    fallback = ScriptedModel(script=[AIMessage(content="in_scope"), _call("describe_releases"),
                                     AIMessage(content="There are releases.")], seen=[])
    asked = _factory(monkeypatch, {PRIMARY: primary, FALLBACK: fallback})
    from app.agent.gateway import run_request
    from tests.agent_helpers import analytics_runtime, request_for

    result = await run_request(request_for(CC, "what is there?"), runtime=analytics_runtime(CC),
                               run_settings=_run_settings(fallbacks=(FALLBACK,)))
    assert asked == [PRIMARY, FALLBACK] and result.answer == "There are releases."


async def test_a_draft_that_fails_its_checks_after_a_proposed_write_is_not_drafted_again(monkeypatch):
    from tests.test_agent_model_router_chunk167 import PRIMARY, _call, _factory, _run_settings
    from tests.test_analytics_agent_chunk124 import CC

    proposed = _action_runner(monkeypatch)
    # the answer states a figure no tool returned: without a write it would be nudged and redrafted
    model = ScriptedModel(script=[AIMessage(content="in_scope"), _call("watch_now", {"what": "route 14"}),
                                  AIMessage(content="Watching it. 2,417 releases were short.")], seen=[])
    _factory(monkeypatch, {PRIMARY: model})
    from app.agent.gateway import run_request
    from tests.agent_helpers import analytics_runtime, request_for

    result = await run_request(request_for(CC, "watch route 14"), runtime=analytics_runtime(CC),
                               run_settings=_run_settings())
    assert proposed == ["watch_now"] and result.retries == 0
    assert "2,417" not in result.answer  # the unbacked figure is still withheld
