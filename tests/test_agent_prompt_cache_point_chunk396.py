"""Chunk 396: one prompt cache point after our own fixed text, off by default.

The front of every answer call is the same from question to question: the built-in tool
descriptions and the system instructions. A provider that caches prompts can keep that front
and bill it at a fraction. The mark that says "cache up to here" is placed by the provider's
adapter when tools are bound, on answer calls only, and only for a model named in
`AGENT_PROMPT_CACHE_MODELS`. Nothing after the front is ever marked: not the conversation, not
the question, not a tool result. No test here calls a provider.
"""

import dataclasses
import json

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.utils.function_calling import convert_to_openai_tool

from app.agent.gateway import run_request, snapshot_settings
from app.agent.gateway.shadow import ShadowClassifier
from app.agent.router import cache_point
from app.agent.router.providers import adapter_for
from app.agent.router.router import ModelRouter
from app.settings import Settings
from tests.agent_helpers import analytics_runtime, request_for
from tests.test_agent_classifier_chunk373 import CapturingModel
from tests.test_agent_intent_shadow_chunk373 import SMALL, _settings, clean  # noqa: F401
from tests.test_agent_mode_on_chunk385 import _scores
from tests.test_agent_model_router_chunk167 import _factory
from tests.test_analytics_agent_chunk124 import CC

BEDROCK = "bedrock_converse:test-answer"
CLAUDE = "anthropic:test-answer"
LOCAL = "ollama:test-answer"
CONVERSE_MARK = {"cachePoint": {"type": "default"}}


def _talk():
    return [SystemMessage(content="You answer from tools."), HumanMessage(content="earlier"),
            AIMessage(content="an earlier answer"), ToolMessage(content="rows", tool_call_id="c1"),
            HumanMessage(content="how many shorts today?")]


# ── the mark itself ─────────────────────────────────────────────────────────


def test_the_converse_mark_is_one_block_after_the_system_text():
    marked = cache_point.mark_fixed_front(_talk(), cache_point.CONVERSE)
    assert marked[0].content == [{"type": "text", "text": "You answer from tools."}, CONVERSE_MARK]


def test_the_anthropic_mark_is_on_the_system_text_block():
    marked = cache_point.mark_fixed_front(_talk(), cache_point.ANTHROPIC)
    assert marked[0].content == [{"type": "text", "text": "You answer from tools.",
                                  "cache_control": {"type": "ephemeral"}}]


def test_nothing_after_the_front_is_marked_and_the_callers_messages_are_untouched():
    talk = _talk()
    for style in (cache_point.CONVERSE, cache_point.ANTHROPIC):
        marked = cache_point.mark_fixed_front(talk, style)
        assert marked[1:] == talk[1:]
        assert json.dumps([m.content for m in marked]).count("cache") == 1
    assert talk[0].content == "You answer from tools."


def test_a_call_with_no_system_text_or_no_style_is_left_as_it_is():
    plain = _talk()[1:]
    assert cache_point.mark_fixed_front(plain, cache_point.CONVERSE) == plain
    assert cache_point.mark_fixed_front(_talk(), None) == _talk()
    assert cache_point.mark_fixed_front("a bare prompt", cache_point.CONVERSE) == "a bare prompt"


def test_a_front_that_is_already_marked_gets_no_second_mark():
    once = cache_point.mark_fixed_front(_talk(), cache_point.CONVERSE)
    assert cache_point.mark_fixed_front(once, cache_point.CONVERSE)[0].content == once[0].content


def test_each_provider_says_how_it_marks_or_that_it_cannot():
    assert adapter_for(BEDROCK).cache_style == cache_point.CONVERSE
    assert adapter_for(CLAUDE).cache_style == cache_point.ANTHROPIC
    assert adapter_for(LOCAL).cache_style is None and adapter_for("openai:x").cache_style is None


# ── the setting ─────────────────────────────────────────────────────────────


def test_it_is_off_by_default_and_names_models_exactly(monkeypatch):
    assert Settings.model_fields["agent_prompt_cache_models"].default == ""
    assert snapshot_settings().model.prompt_cache_models == ()
    from app.settings import settings
    monkeypatch.setattr(settings, "agent_prompt_cache_models", f" {BEDROCK} , {CLAUDE},")
    assert snapshot_settings().model.prompt_cache_models == (BEDROCK, CLAUDE)


# ── through the gateway, with scripted models ───────────────────────────────


def _answering() -> CapturingModel:
    # the topic gate's verdict first (a call without tools), then the answer
    return CapturingModel(script=[AIMessage(content="in_scope"), AIMessage(content="Fine.")],
                          seen=[], messages=[], bound=[])


async def _ask(monkeypatch, question, *, answer_name=BEDROCK, cached=(BEDROCK,), mode="off",
               classifier=None, prior=()):
    answer = _answering()
    _factory(monkeypatch, {answer_name: answer, SMALL: classifier or _scores()})
    base = _settings(mode=mode, routes=json.dumps({"ask.classify": {"small": [SMALL]}}))
    rs = dataclasses.replace(base, model=dataclasses.replace(
        base.model, name=answer_name, prompt_cache_models=tuple(cached)))
    await run_request(request_for(CC, question), runtime=analytics_runtime(CC), run_settings=rs,
                      prior_turns=tuple(prior), classifier=ShadowClassifier(ModelRouter()))
    return answer


def _front(model: CapturingModel):
    """What a provider would cache: the tools bound and the system message sent."""
    # as a provider is sent them: name, description and argument schema, in the order bound
    tools = [json.dumps(convert_to_openai_tool(t), sort_keys=True) for t in model.bound[-1]["tools"]]
    system = [m for m in model.messages if isinstance(m, SystemMessage)][-1]
    return tools, system.content


def _gate_prompt(model: CapturingModel):
    return next(m for m in model.messages if isinstance(m, SystemMessage)).content


async def test_an_answer_call_of_a_named_model_carries_exactly_one_mark(monkeypatch):
    prior = [{"role": "user", "content": "earlier"}, {"role": "assistant", "content": "before"}]
    answer = await _ask(monkeypatch, "how many shorts today?", prior=prior)
    _, system = _front(answer)
    assert system[-1] == CONVERSE_MARK and system[0]["type"] == "text"
    assert isinstance(_gate_prompt(answer), str)  # the gate's own call has no tools and no mark
    rest = [m for m in answer.messages if not isinstance(m, SystemMessage)]
    assert rest and "cachePoint" not in json.dumps([m.content for m in rest], default=str)
    assert json.dumps([m.content for m in answer.messages], default=str).count("cachePoint") == 1


async def test_two_different_questions_send_the_same_front_byte_for_byte(monkeypatch):
    first = _front(await _ask(monkeypatch, "how many shorts today?"))
    second = _front(await _ask(monkeypatch, "was route 14 late yesterday?",
                               prior=[{"role": "user", "content": "x"}]))
    assert first == second


async def test_a_model_that_is_not_named_gets_no_mark(monkeypatch):
    answer = await _ask(monkeypatch, "how many shorts today?", cached=())
    assert isinstance(_front(answer)[1], str)
    other = await _ask(monkeypatch, "how many shorts today?", cached=("bedrock_converse:other",))
    assert isinstance(_front(other)[1], str)


async def test_a_provider_that_cannot_cache_gets_no_mark_even_when_named(monkeypatch):
    answer = await _ask(monkeypatch, "how many shorts today?", answer_name=LOCAL, cached=(LOCAL,))
    assert isinstance(_front(answer)[1], str)


async def test_the_classifier_call_is_never_marked(monkeypatch):
    classifier = _scores()
    await _ask(monkeypatch, "how many shorts today?", mode="shadow", classifier=classifier,
               cached=(BEDROCK, SMALL))
    assert classifier.messages
    assert "cache" not in json.dumps([m.content for m in classifier.messages], default=str)
