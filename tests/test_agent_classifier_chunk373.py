"""The classifier's model call (chunk 373): one small call that only fills in a form.

`QuestionClassifier.score` sends the question, the shortlisted subjects and the glossary, and
forces the model to answer by calling `record_scores`. The reply is checked by `parse_scores`.
A reply that is not the form, a provider error or a reply after the time limit is a
`ClassifierFailure` with a named reason; the classifier never guesses.
"""

import pytest
from langchain_core.messages import AIMessage

from app.agent.intent.classifier import (
    INSTRUCTIONS_VERSION,
    QuestionClassifier,
    SubjectOption,
    scores_form,
)
from app.agent.intent.scores import ClassifierFailure
from tests.test_agent_intent_chunk373 import _raw
from tests.test_agent_run_deadline_chunk155 import HangingModel
from tests.test_analytics_agent_chunk124 import ScriptedModel

SUBJECTS = (
    SubjectOption("s1", "site=Brighton measure=shorts date=2026-12-20 (user_words, turn 1)"),
    SubjectOption("s3a", "handheld_call=4471 outcome=failed (user_words, turn 2)"),
    SubjectOption("s3b", "route=14 measure=departure_delay (tool_args, turn 3)"),
)
GLOSSARY = {"sites": ("Brighton",), "measures": ("shorts", "fill rate")}
QUESTION = "Back to Brighton shorts. What about yesterday?"


class CapturingModel(ScriptedModel):
    """A scripted model that keeps the messages it was sent and the tools it was bound with."""

    messages: list = []
    bound: list = []

    def bind_tools(self, tools, **kwargs):
        self.bound.append({"tools": list(tools), **kwargs})
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        self.messages.extend(messages)
        return super()._generate(messages, stop, run_manager, **kwargs)


class BrokenModel(ScriptedModel):
    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        raise RuntimeError("ThrottlingException: slow down")


def _replying(args=None) -> CapturingModel:
    call = {"id": "c1", "name": "record_scores", "args": args if args is not None else _raw()}
    return CapturingModel(script=[AIMessage(content="", tool_calls=[call])], seen=[],
                          messages=[], bound=[])


async def _score(model, subjects=SUBJECTS, timeout_seconds=3.0):
    return await QuestionClassifier(model).score(
        QUESTION, subjects=subjects, glossary=GLOSSARY, timeout_seconds=timeout_seconds)


# ============================================================ 1. what is sent


async def test_the_model_is_forced_to_answer_with_the_form():
    model = _replying()
    await _score(model)
    (bound,) = model.bound
    assert bound["tool_choice"] == "record_scores"
    assert [tool["name"] for tool in bound["tools"]] == ["record_scores"]


async def test_the_question_the_subjects_and_the_glossary_are_sent_as_data():
    model = _replying()
    await _score(model)
    instructions, data = (m.content for m in model.messages)
    assert "record_scores" in instructions and "never answer the question" in instructions
    assert QUESTION in data
    assert "s1: site=Brighton measure=shorts" in data and "s3b: route=14" in data
    assert "sites: Brighton" in data and "measures: shorts, fill rate" in data
    assert data.index("<data>") < data.index(QUESTION) < data.index("</data>")


def test_the_form_offers_exactly_the_shortlisted_subjects_and_standalone():
    form = scores_form(("s1", "s3a"))
    focus = form["input_schema"]["properties"]["focus"]
    assert sorted(focus["properties"]) == ["s1", "s3a", "standalone"]
    assert focus["additionalProperties"] is False
    assert sorted(form["input_schema"]["required"]) == [
        "capabilities", "focus", "scope", "signals", "work"]
    signals = form["input_schema"]["properties"]["signals"]
    assert sorted(signals["properties"]) == ["has_reference", "unsupported"]


# ============================================================ 2. what comes back


async def test_a_filled_in_form_becomes_checked_scores():
    scores = await _score(_replying())
    assert scores.work["lookup"] == pytest.approx(0.82) and scores.focus["s1"] == pytest.approx(0.91)


async def test_with_no_subjects_the_form_offers_only_standalone():
    args = _raw(focus={"standalone": 1.0})
    scores = await _score(_replying(args), subjects=())
    assert scores.focus == {"standalone": 1.0}


@pytest.mark.parametrize("reply, reason", [
    (AIMessage(content="It is a lookup."), "schema"),
    (AIMessage(content="", tool_calls=[{"id": "c1", "name": "other_tool", "args": {}}]), "schema"),
    (AIMessage(content="", tool_calls=[{"id": "c1", "name": "record_scores",
                                        "args": {"scope": {}}}]), "schema"),
])
async def test_a_reply_that_is_not_the_form_is_a_failure(reply, reason):
    model = CapturingModel(script=[reply], seen=[], messages=[], bound=[])
    with pytest.raises(ClassifierFailure) as failure:
        await _score(model)
    assert failure.value.reason == reason


async def test_an_invented_subject_is_a_failure():
    args = _raw(focus={"s1": 0.5, "s9": 0.3, "s3b": 0.1, "standalone": 0.1})
    with pytest.raises(ClassifierFailure) as failure:
        await _score(_replying(args))
    assert failure.value.reason == "unknown_focus"


async def test_a_provider_error_is_a_failure_and_never_raises_through():
    with pytest.raises(ClassifierFailure) as failure:
        await _score(BrokenModel(script=[], seen=[]))
    assert failure.value.reason == "provider_error"


async def test_a_reply_after_the_time_limit_is_a_failure_and_the_call_is_cancelled():
    model = HangingModel(script=[], seen=[])
    with pytest.raises(ClassifierFailure) as failure:
        await _score(model, timeout_seconds=0.05)
    assert failure.value.reason == "timeout" and model.was_cancelled


def test_the_instructions_carry_a_version():
    assert INSTRUCTIONS_VERSION == "3"


def test_the_instructions_say_what_the_assistant_cannot_do():
    from app.agent.intent.classifier import INSTRUCTIONS
    for limit in ("cannot change", "contact", "print", "control a device"):
        assert limit in INSTRUCTIONS
