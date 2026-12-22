"""Chunk 386: the clarification card - asked once, used once, access rechecked on resume.

When two earlier subjects fit a follow-up equally, the reply is a card with one button per
subject. The gateway saves the open choice (the question, the decision so far, the subjects on
offer) behind the `ChoiceStore` port. Pressing a button resumes the same question with the
chosen subject: the classifier is not asked again, today's access decides whether the subject
may still be recalled, and the figures are fetched fresh.
"""

import json
from datetime import datetime, timedelta, timezone

from langchain_core.messages import AIMessage

from app.agent.gateway import replies, run_request
from app.agent.gateway.memory import subject_row
from app.agent.gateway.shadow import ShadowClassifier
from app.agent.router.router import ModelRouter
from tests.agent_helpers import analytics_runtime, request_for
from tests.test_agent_classifier_chunk373 import CapturingModel
from tests.test_agent_focus_subjects_chunk380 import _subject
from tests.test_agent_intent_chunk373 import _raw
from tests.test_agent_intent_shadow_chunk373 import (  # noqa: F401 - autouse fixture
    CC,
    PRIMARY,
    SMALL,
    _settings,
    clean,
)
from tests.test_agent_mode_on_chunk385 import ROUTES, _answer
from tests.test_agent_model_router_chunk167 import _factory
from tests.test_agent_subject_memory_chunk381 import MemoryStore
from tests.test_agent_usage_log_chunk372 import RecordingLog


class MemoryChoices:
    """A choice store that keeps what it was handed."""

    def __init__(self):
        self.opened: list[tuple[dict, object]] = []
        self.closed: list[dict] = []

    async def open(self, row, *, data_scope):
        self.opened.append((dict(row), data_scope))

    async def close_open(self, **query):
        self.closed.append(query)


def _subjects() -> MemoryStore:
    recently = datetime.now(timezone.utc) - timedelta(minutes=5)
    return MemoryStore([
        {**subject_row(s, tenant=CC, conversation_id="conv-1", partition="", user_id="test-user"),
         "asked_at": recently}
        for s in (_subject(1, site="BRI", typed=("route",), route="14", day="2026-12-17"),
                  _subject(2, site="BRI", typed=("item_number",), item_number="100230"))])


def _unclear() -> CapturingModel:
    args = _raw(focus={"s1": 0.47, "s2": 0.45, "standalone": 0.08}, has_reference=0.9)
    call = {"id": "c1", "name": "record_scores", "args": args}
    return CapturingModel(script=[AIMessage(content="", tool_calls=[call])], seen=[],
                          messages=[], bound=[])


async def _ask(monkeypatch, *, classifier=None, answer=None, choices=None, subjects=None,
               question="and yesterday?", **fields):
    models = {SMALL: classifier or _unclear(), PRIMARY: answer or _answer()}
    asked = _factory(monkeypatch, models)
    log = RecordingLog()
    fields.setdefault("conversation_id", "conv-1")
    result = await run_request(
        request_for(CC, question, **fields), runtime=analytics_runtime(CC),
        run_settings=_settings(mode="on", routes=ROUTES),
        classifier=ShadowClassifier(ModelRouter()), usage_log=log,
        subject_store=subjects if subjects is not None else _subjects(), choice_store=choices)
    return result, asked, log.rows[0]


# ── asking ──────────────────────────────────────────────────────────────────


async def test_an_unclear_follow_up_gets_a_card_with_one_button_per_subject(monkeypatch):
    choices = MemoryChoices()
    result, asked, row = await _ask(monkeypatch, choices=choices, site_id="BRI",
                                    asked_text="and yesterday?")
    assert asked == [SMALL] and row["outcome"] == "clarified"
    (block,) = result.blocks
    assert block["type"] == "choice" and block["question"] == replies.WHICH_ONE
    # the two subjects, then the way out of the card (chunk 404)
    assert [option["id"] for option in block["options"]] == ["s1", "s2", "standalone"]
    first = block["options"][0]
    assert first["label"].startswith("Route 14")  # a line a person can read (chunk 395)
    (saved, scope), = choices.opened
    assert first["command"] == {"kind": "ask_focus",
                                "payload": {"choice_id": saved["choice_id"], "subject_id": "s1"}}
    assert saved["tenant"] == CC and saved["conversation_id"] == "conv-1"
    assert saved["user_id"] == "test-user" and saved["site_id"] == "BRI"
    assert saved["question"] == "and yesterday?" and saved["subject_ids"] == ["s1", "s2", "standalone"]
    assert saved["decision"]["work"] == "lookup" and saved["decision"]["capabilities"] == ["analytics"]
    assert saved["expires_at"] > datetime.now(timezone.utc)


async def test_a_new_message_closes_the_clarification_that_was_open(monkeypatch):
    choices = MemoryChoices()
    await _ask(monkeypatch, choices=choices)
    assert choices.closed == [{"tenant": CC, "conversation_id": "conv-1", "partition": ""}]


async def test_without_a_conversation_the_question_is_asked_in_words_only(monkeypatch):
    choices = MemoryChoices()
    result, _, _ = await _ask(monkeypatch, choices=choices, conversation_id=None,
                              subjects=MemoryStore())
    assert result.blocks == () and choices.opened == []


async def test_a_reply_to_a_clarification_that_is_still_unclear_gets_no_second_card(monkeypatch):
    choices = MemoryChoices()
    result, asked, row = await _ask(monkeypatch, choices=choices, is_clarification_reply=True)
    assert result.answer == replies.REPHRASE and result.blocks == ()
    assert choices.opened == [] and asked == [SMALL] and row["outcome"] == "clarified"


async def test_a_choice_store_that_fails_still_asks_in_words(monkeypatch):
    class Broken(MemoryChoices):
        async def open(self, row, *, data_scope):
            raise RuntimeError("the choices table is away")

    result, _, row = await _ask(monkeypatch, choices=Broken())
    assert result.blocks == () and result.answer.startswith(replies.WHICH_ONE)
    assert row["outcome"] == "clarified"


# ── resuming ────────────────────────────────────────────────────────────────

DECISION = {"work": "lookup", "capabilities": ["analytics"], "command_tool": None}


async def test_a_pressed_button_resumes_with_the_chosen_subject_and_no_second_classification(
        monkeypatch):
    answer = _answer("14 yesterday.")
    result, asked, row = await _ask(
        monkeypatch, answer=answer, choices=MemoryChoices(),
        resumed_choice={"subject_id": "s1", "decision": DECISION})
    assert asked == [PRIMARY] and result.answer == "14 yesterday." and row["outcome"] == "answered"
    sent = "\n".join(str(m.content) for m in answer.messages)
    assert "and yesterday?" in sent and "The person named: route=14 day=2026-12-17" in sent
    assert "item_number=100230" not in sent  # the subject that was not chosen is not sent


async def test_a_resumed_subject_the_person_may_no_longer_recall_gets_no_answer(monkeypatch):
    # today's access is rechecked by the subject store: it no longer returns the subject
    result, asked, row = await _ask(
        monkeypatch, choices=MemoryChoices(), subjects=MemoryStore(),
        resumed_choice={"subject_id": "s1", "decision": DECISION})
    assert asked == [] and result.answer == replies.CHOICE_GONE and row["outcome"] == "clarified"


async def test_a_resumed_choice_is_still_cut_by_todays_permissions(monkeypatch):
    decision = {"work": "action", "capabilities": ["tasks"], "command_tool": "propose_create_user"}
    result, asked, _ = await _ask(
        monkeypatch, choices=MemoryChoices(), allowed_permissions=frozenset({"ask"}),
        resumed_choice={"subject_id": "s1", "decision": decision})
    assert asked == [] and result.answer == replies.NO_PERMISSION


def test_the_saved_decision_holds_no_text_and_no_figure():
    from app.agent.gateway.choices import decision_of
    from app.agent.intent.decision import IntentResult

    intent = IntentResult(scope="in_scope", work="analysis", capabilities=frozenset({"logs"}),
                          focus="ambiguous", clarify_options=("s1", "s2"))
    assert json.loads(json.dumps(decision_of(intent, command_tool=None))) == {
        "work": "analysis", "capabilities": ["logs"], "command_tool": None}
