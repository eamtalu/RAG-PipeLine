"""Chunk 404: a clarification card gives a real choice, and only choices a person can read.

Seen on dev, 22 December 2026: for "and the day before?" the model was unsure between the route
BRI14 subject (0.40) and a new question (0.20), and the card showed only the route. Another card
offered "An earlier question on yesterday", which says nothing about what would be chosen.
Now every card ends with "A new question", and a subject that names nothing (no route, item,
request, measure or filter) stays on offer to the classifier but is never a button.
"""

from datetime import datetime, timedelta, timezone

from app.agent.gateway import replies
from app.agent.gateway.memory import subject_row
from tests.test_agent_clarification_card_chunk386 import (
    DECISION, MemoryChoices, _answer, _ask, _raw)
from tests.test_agent_classifier_chunk373 import CapturingModel
from tests.test_agent_focus_subjects_chunk380 import _subject
from tests.test_agent_intent_shadow_chunk373 import CC, clean  # noqa: F401
from tests.test_agent_subject_memory_chunk381 import MemoryStore
from langchain_core.messages import AIMessage

ROUTE = dict(typed=("route",), route="BRI14", day="2026-12-21")
VAGUE = dict(day="2026-12-21")  # a run that read only a day: nothing a person would recognise


def _store(*subjects) -> MemoryStore:
    recently = datetime.now(timezone.utc) - timedelta(minutes=5)
    return MemoryStore([
        {**subject_row(s, tenant=CC, conversation_id="conv-1", partition="", user_id="test-user"),
         "asked_at": recently} for s in subjects])


def _scoring(focus: dict, has_reference: float = 0.9) -> CapturingModel:
    call = {"id": "c1", "name": "record_scores", "args": _raw(focus=focus, has_reference=has_reference)}
    return CapturingModel(script=[AIMessage(content="", tool_calls=[call])], seen=[], messages=[],
                          bound=[])


async def test_one_close_subject_is_offered_beside_a_new_question(monkeypatch):
    """The dev case: route 0.40, a new question 0.20, too close to tell apart."""
    choices = MemoryChoices()
    result, _, row = await _ask(
        monkeypatch, classifier=_scoring({"s1": 0.4, "standalone": 0.2}), choices=choices,
        subjects=_store(_subject(1, **ROUTE)), question="and the day before?", site_id="BRI",
        asked_text="and the day before?")
    (card,) = result.blocks
    labels = [option["label"] for option in card["options"]]
    assert labels[0].startswith("Route BRI14") and labels[-1] == replies.NEW_QUESTION
    assert result.answer.endswith("- " + replies.NEW_QUESTION)
    (saved, _), = choices.opened
    assert saved["subject_ids"] == ["s1", "standalone"]
    assert row["outcome"] == "clarified"


async def test_a_subject_that_names_nothing_is_not_a_button_but_is_still_offered(monkeypatch):
    classifier = _scoring({"s1": 0.45, "s2": 0.42, "standalone": 0.13})
    result, _, _ = await _ask(
        monkeypatch, classifier=classifier, choices=MemoryChoices(),
        subjects=_store(_subject(1, **ROUTE), _subject(2, **VAGUE)), question="and yesterday?",
        site_id="BRI", asked_text="and yesterday?")
    (card,) = result.blocks
    assert [o["command"]["payload"]["subject_id"] for o in card["options"]] == ["s1", "standalone"]
    assert "An earlier question" not in result.answer
    assert "s2" in str(classifier.messages)  # the classifier still saw it


async def test_with_only_vague_subjects_the_person_is_asked_in_words(monkeypatch):
    result, _, row = await _ask(
        monkeypatch, classifier=_scoring({"s2": 0.45, "standalone": 0.4}), choices=MemoryChoices(),
        subjects=_store(_subject(2, **VAGUE)), question="and yesterday?", site_id="BRI",
        asked_text="and yesterday?")
    assert result.answer == replies.REPHRASE and not result.blocks
    assert row["outcome"] == "clarified"


async def test_pressing_a_new_question_answers_it_on_its_own(monkeypatch):
    answer = _answer("No van ran.")
    result, asked, row = await _ask(
        monkeypatch, answer=answer, choices=MemoryChoices(), subjects=_store(_subject(1, **ROUTE)),
        resumed_choice={"subject_id": "standalone", "decision": DECISION})
    assert result.answer == "No van ran." and row["outcome"] == "answered"
    assert "route=BRI14" not in "\n".join(str(m.content) for m in answer.messages)
    assert not [e for e in result.trace.events if e["kind"] == "context"]


async def test_review5_a_resumed_question_naming_a_covered_metric_keeps_the_metric_only_plan(
        monkeypatch):
    """Codex's fifth review of Gate 2 step M: a button press rebuilt the plan without the
    published-metric check, so the legacy release tools came back. Both resume paths now plan
    the metrics tool alone for a question naming a covered metric."""
    import json

    from tests.test_agent_mode_on_chunk385 import _never_reads

    for chosen in ("standalone", "s1"):
        answer = _never_reads()  # nudged once to read the metric, so it answers twice
        result, _asked, _row = await _ask(
            monkeypatch, answer=answer, choices=MemoryChoices(),
            subjects=_store(_subject(1, **ROUTE)),
            resumed_choice={"subject_id": chosen, "decision": DECISION},
            question="how many short releases yesterday?",
            glossary={"metrics": ("short releases",)})
        plan = next(json.loads(e["detail"]) for e in result.trace.events if e["kind"] == "plan")
        assert plan["command_tool"] == "get_metric", chosen
        assert "aggregate_releases" not in plan["tools_shown"], chosen
