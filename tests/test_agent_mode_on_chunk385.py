"""Chunk 385: mode `on` - the gateway classifies, plans and then answers.

With `AGENT_CLASSIFIER_MODE=on` a question is scored first. Code turns the scores into a plan:
off topic, a greeting, "I can't do that yet", "you may not do that" and "which one did you
mean?" each get a fixed reply with no answer model called; everything else is answered by the
planned agent on the planned tier with the planned and permitted tools. The mode is off by
default and nothing here switches it on.
"""

import json
from datetime import datetime, timedelta, timezone

from langchain_core.messages import AIMessage

from app.agent.gateway import run_request
from app.agent.gateway import replies
from app.agent.gateway.memory import subject_row
from app.agent.gateway.shadow import ShadowClassifier
from app.agent.profiles import load_profile
from app.agent.router.router import ModelRouter
from tests.agent_helpers import analytics_runtime, request_for
from tests.test_agent_classifier_chunk373 import CapturingModel
from tests.test_agent_focus_subjects_chunk380 import _subject
from tests.test_agent_intent_chunk373 import _raw
from tests.test_agent_intent_shadow_chunk373 import (  # noqa: F401 - autouse fixture
    CC,
    PRIMARY,
    SMALL,
    _events,
    _settings,
    clean,
)
from tests.test_agent_model_router_chunk167 import _factory
from tests.test_agent_subject_memory_chunk381 import MemoryStore
from tests.test_agent_usage_log_chunk372 import RecordingLog
from tests.test_analytics_agent_chunk124 import ScriptedModel

STRONG = "ollama:strong"
ROUTES = json.dumps({"ask.classify": {"small": [SMALL]},
                     "ask.answer": {"fast": [PRIMARY], "strong": [STRONG]}})
ALONE = {"focus": {"standalone": 1.0}, "has_reference": 0.1}


def _scores(**over) -> CapturingModel:
    call = {"id": "c1", "name": "record_scores", "args": _raw(**{**ALONE, **over})}
    return CapturingModel(script=[AIMessage(content="", tool_calls=[call])], seen=[],
                          messages=[], bound=[])


def _never_reads() -> CapturingModel:
    """An answer model in a metric run that never calls get_metric, on its first draft or on
    the nudged second one (eighth review of Gate 2 step M)."""
    return CapturingModel(script=[AIMessage(content="Fine."), AIMessage(content="Still fine.")],
                          seen=[], messages=[], bound=[])


def _answer(text: str = "Fine.") -> CapturingModel:
    """The answer model of a planned data run: it reads, then answers (chunk 403: a planned
    data question answered without any tool call is drafted once more)."""
    read = AIMessage(content="", tool_calls=[{"id": "r1", "name": "describe_releases", "args": {}}])
    return CapturingModel(script=[read, AIMessage(content=text)], seen=[], messages=[], bound=[])


def _work(kind: str) -> dict:
    work = dict.fromkeys(("lookup", "analysis", "diagnosis", "action"), 0.02)
    return {**work, kind: 0.94}


async def _ask(monkeypatch, classifier, answer=None, *, question="how many shorts today?",
               store=None, prior_turns=(), routes=ROUTES, **fields):
    models = {SMALL: classifier, PRIMARY: answer or _answer(), STRONG: answer or _answer()}
    asked = _factory(monkeypatch, models)
    log = RecordingLog()
    result = await run_request(
        request_for(CC, question, **fields), runtime=analytics_runtime(CC),
        prior_turns=prior_turns, run_settings=_settings(mode="on", routes=routes),
        classifier=ShadowClassifier(ModelRouter()), subject_store=store, usage_log=log)
    return result, asked, log.rows[0]


# ── an ordinary question ────────────────────────────────────────────────────


async def test_a_question_is_classified_first_and_then_answered_without_a_second_gate(monkeypatch):
    answer = _answer()
    result, asked, row = await _ask(monkeypatch, _scores(), answer)
    assert result.answer == "Fine." and asked == [SMALL, PRIMARY]
    # the read and the answer, and no topic-gate call: the classifier already judged the topic
    assert len(answer.seen) == 2
    (event,) = _events(result, "intent")
    assert json.loads(event["detail"])["mode"] == "on"
    assert row["outcome"] == "answered" and row["tier"] == "fast"


async def test_diagnosis_is_answered_by_the_strong_tier(monkeypatch):
    result, asked, row = await _ask(monkeypatch, _scores(work=_work("diagnosis")))
    assert asked == [SMALL, STRONG] and row["tier"] == "strong" and result.answer == "Fine."


async def test_a_question_that_stands_alone_is_sent_no_earlier_turn(monkeypatch):
    answer = _answer()
    earlier = [{"role": "user", "content": "an unrelated earlier question"},
               {"role": "assistant", "content": "an unrelated earlier answer"}]
    await _ask(monkeypatch, _scores(), answer, prior_turns=earlier)
    assert "unrelated earlier" not in "\n".join(str(m.content) for m in answer.messages)


# ── the fixed replies: no answer model is called ────────────────────────────


async def test_off_topic_is_declined_with_the_profiles_text(monkeypatch):
    result, asked, row = await _ask(
        monkeypatch, _scores(scope={"in_scope": 0.02, "meta": 0.02, "out_of_scope": 0.96}))
    assert asked == [SMALL] and result.answer == load_profile("analytics").decline
    assert (result.stop_reason, result.declined, row["outcome"]) == ("declined", "off_topic", "declined")


async def test_a_greeting_gets_the_fixed_greeting(monkeypatch):
    result, asked, row = await _ask(
        monkeypatch, _scores(scope={"in_scope": 0.05, "meta": 0.93, "out_of_scope": 0.02}))
    assert asked == [SMALL] and result.answer == replies.GREETING
    assert row["outcome"] == "fixed_reply"


async def test_a_request_nothing_can_serve_gets_the_cannot_yet_reply(monkeypatch):
    nothing = {"analytics": 0.02, "logs": 0.03, "tasks": 0.04}
    result, asked, row = await _ask(monkeypatch, _scores(capabilities=nothing, unsupported=0.95),
                                    question="email the supplier and order 500 more")
    assert asked == [SMALL] and result.answer == replies.CANNOT_YET
    assert row["outcome"] == "fixed_reply"


async def test_a_classifier_failure_asks_once_and_calls_no_answer_model(monkeypatch):
    prose = ScriptedModel(script=[AIMessage(content="It is a lookup.")], seen=[])
    result, asked, row = await _ask(monkeypatch, prose)
    assert asked == [SMALL] and result.answer == replies.REPHRASE
    assert row["outcome"] == "clarified" and not result.tool_calls
    (event,) = _events(result, "classifier_failed")
    assert event["detail"] == "schema"


# ── an earlier subject ──────────────────────────────────────────────────────


def _store(*subjects) -> MemoryStore:
    recently = datetime.now(timezone.utc) - timedelta(minutes=5)
    return MemoryStore([
        {**subject_row(s, tenant=CC, conversation_id="conv-1", partition="", user_id="test-user"),
         "asked_at": recently} for s in subjects])


async def test_the_chosen_subject_is_carried_and_the_earlier_turns_are_not(monkeypatch):
    store = _store(_subject(7, typed=("route",), route="14", day="2026-12-17"))
    answer = _answer()
    earlier = [{"role": "assistant", "content": "an unrelated earlier answer with 1,240 in it"}]
    classifier = _scores(focus={"s7": 0.92, "standalone": 0.08}, has_reference=0.9)
    result, _, _ = await _ask(monkeypatch, classifier, answer, question="and the day before?",
                              store=store, prior_turns=earlier, conversation_id="conv-1")
    sent = "\n".join(str(m.content) for m in answer.messages)
    assert "The person named: route=14" in sent and "and the day before?" in sent
    assert "1,240" not in sent and "unrelated earlier" not in sent
    assert result.answer == "Fine."


async def test_two_subjects_too_close_are_asked_about_and_no_answer_model_is_called(monkeypatch):
    store = _store(_subject(1, site="BRI", typed=("route",), route="14"),
                   _subject(2, site="LON", typed=("item_number",), item_number="100230"))
    classifier = _scores(focus={"s1": 0.47, "s2": 0.45, "standalone": 0.08}, has_reference=0.9)
    result, asked, row = await _ask(monkeypatch, classifier, question="and yesterday?",
                                    store=store, conversation_id="conv-1")
    assert asked == [SMALL] and row["outcome"] == "clarified"
    assert result.answer.startswith(replies.WHICH_ONE)
    assert "Route 14" in result.answer and "Item 100230" in result.answer  # readable (chunk 395)


async def test_a_follow_up_with_nothing_saved_asks_to_rephrase(monkeypatch):
    classifier = _scores(has_reference=0.95)
    result, asked, row = await _ask(monkeypatch, classifier, question="and yesterday?")
    assert asked == [SMALL] and result.answer == replies.REPHRASE and row["outcome"] == "clarified"


# ── commands and permissions ────────────────────────────────────────────────


async def test_a_denied_command_gets_the_access_refusal_and_no_answer_model(monkeypatch):
    result, asked, row = await _ask(
        monkeypatch, _scores(), question="/create-user Sam", command_tool="propose_create_user",
        allowed_permissions=frozenset({"ask"}))
    assert asked == [SMALL] and result.answer == replies.NO_PERMISSION
    assert (result.declined, row["outcome"]) == ("no_permission", "declined")


async def test_an_allowed_command_runs_although_the_model_scored_it_as_a_lookup(monkeypatch):
    answer = _answer("A reminder form.")
    low_tasks = {"analytics": 0.6, "logs": 0.05, "tasks": 0.04}
    result, asked, row = await _ask(
        monkeypatch, _scores(capabilities=low_tasks, unsupported=0.9), answer,
        question="/remind-me check Brighton at 3", command_tool="propose_reminder",
        allowed_permissions=frozenset({"ask"}))
    assert result.answer == "A reminder form." and row["outcome"] == "answered"
    bound = [tool["name"] if isinstance(tool, dict) else tool.name for tool in answer.bound[0]["tools"]]
    assert "propose_reminder" in bound and "propose_schedule" not in bound
    assert "propose_create_user" not in bound


async def test_a_hidden_tool_the_request_does_not_need_never_causes_a_refusal(monkeypatch):
    # this person may not manage users; they ask a figure, which they may
    result, asked, row = await _ask(monkeypatch, _scores(),
                                    allowed_permissions=frozenset({"ask"}))
    assert result.answer == "Fine." and row["outcome"] == "answered"


async def test_an_action_the_person_has_no_tool_for_is_refused_as_access(monkeypatch):
    tasks = {"analytics": 0.05, "logs": 0.03, "tasks": 0.95}
    result, asked, row = await _ask(
        monkeypatch, _scores(work=_work("action"), capabilities=tasks),
        question="set up a weekly schedule for the stock report",
        allowed_permissions=frozenset())
    assert asked == [SMALL] and result.answer == replies.NO_PERMISSION


# ── the mode itself ─────────────────────────────────────────────────────────


def test_the_mode_on_is_a_known_value_and_off_is_still_the_default():
    from app.agent.gateway.shadow import classifier_mode_of
    from app.settings import Settings

    assert classifier_mode_of("on") == "on" and classifier_mode_of("") == "off"
    assert Settings.model_fields["agent_classifier_mode"].default == "off"


# ── the rule layer names the command's tool ─────────────────────────────────


def test_an_allowed_action_command_names_its_own_tool():
    from app.services.access.authorization.records import AccessRecord
    from app.services.ask import slash

    picker = AccessRecord("c", "u", "U", "picker", "Picker", "active", False, ("BRI",),
                          {"ask": "allowed"})
    assert slash.command_tool(picker, "/remind-me at 5 check route 14") == "propose_reminder"
    assert slash.command_tool(picker, "/remind at 5") == "propose_reminder"
    assert slash.command_tool(picker, "/create-user Sam") is None   # not allowed for a picker
    assert slash.command_tool(picker, "/graph fill rate") is None   # a shortcut is no action
    assert slash.command_tool(picker, "/brief") is None             # a report needs no model
    assert slash.command_tool(picker, "remind me at 5") is None     # not a command at all
    assert slash.command_tool(None, "/remind-me at 5") is None


async def test_review_a_published_metric_is_answered_although_the_classifier_voted_unsupported(
        monkeypatch):
    """Review of Gate 2 step M: "I can't do that yet" only after the dictionary has no published
    metric for it. The classifier votes the fill-rate question unsupported; the request's glossary
    holds "fill rate", so the run goes to the answer model."""
    nothing = {"analytics": 0.02, "logs": 0.03, "tasks": 0.04}
    answer = _never_reads()
    result, asked, row = await _ask(monkeypatch, _scores(capabilities=nothing, unsupported=0.95),
                                    answer=answer,
                                    question="what was fill rate at Brighton today?",
                                    glossary={"metrics": ("Fill rate", "fill rate")})
    assert result.answer != replies.CANNOT_YET
    assert asked[0] == SMALL and len(asked) > 1
    # seventh review: the scripted model never read the metric, so the fixed "not read" reply
    # is shown rather than its prose
    from app.agent.runtime.governed import NOT_READ
    assert result.answer == NOT_READ and row["outcome"] == "withheld"
    # fourth review: the governed figure can only come from the dictionary, so the answer model
    # is offered get_metric alone among the data tools (no release or log tool)
    data_tools = {getattr(t, "name", None) for call in answer.bound for t in call["tools"]}
    assert "get_metric" in data_tools
    assert not data_tools & {"aggregate_releases", "describe_releases", "list_transactions"}


async def test_review5_a_refused_metric_never_reaches_the_person_as_a_percentage(monkeypatch):
    """Codex's fifth review of Gate 2 step M: get_metric refuses, the model still writes "Fill
    rate was 91.2%"; percentages skip the usual grounding, so the governed run shows the tool's
    refusal instead of the figure."""
    calls = [{"id": "m1", "name": "get_metric",
              "args": {"metric": "fill rate", "start": "2026-12-21", "end": "2026-12-21"}}]
    answer = CapturingModel(script=[AIMessage(content="", tool_calls=calls),
                                    AIMessage(content="Fill rate was 91.2%.")],
                            seen=[], messages=[], bound=[])
    result, _asked, _row = await _ask(monkeypatch, _scores(), answer=answer,
                                      question="what was fill rate at Brighton yesterday?",
                                      glossary={"metrics": ("fill rate",)},
                                      # a Brighton person with Brighton selected: the executor
                                      # checks this scope before the governed tool (step J)
                                      data_scope=_BRIGHTON)
    assert "91.2" not in result.answer
    assert result.answer.startswith("That figure is not available")


async def test_review6_punctuated_and_decomposed_aliases_reach_the_metrics_plan(monkeypatch):
    """Codex's sixth review of Gate 2 step M: "fill rate (units)" and a decomposed "réserve"
    were missed by routing and got the fixed "can't do that yet" reply."""
    import unicodedata

    nothing = {"analytics": 0.02, "logs": 0.03, "tasks": 0.04}
    decomposed = unicodedata.normalize("NFD", "réserve")
    for question, word in (("what was fill rate (units) at Brighton today?", "fill rate (units)"),
                           (f"la {decomposed} à Brighton", "réserve")):
        result, _asked, _row = await _ask(monkeypatch,
                                          _scores(capabilities=nothing, unsupported=0.95),
                                          answer=_never_reads(),
                                          question=question, glossary={"metrics": (word,)})
        assert result.answer != replies.CANNOT_YET, question


def _brighton():
    from app.services.scoped_data import DataScope

    return DataScope(CC, site_ids=("BRI",), selected_site="BRI")


_BRIGHTON = _brighton()


def _served_fill_rate(value: float) -> str:
    import json

    return json.dumps({"metric": {"key": "fill_rate", "name": "Fill rate", "version": 1,
                                  "unit": "share"},
                       "value": value, "site": "BRI",
                       "window": {"from": "2026-12-21", "to": "2026-12-21",
                                  "timezone": "Europe/London"},
                       "source": {"key": "wms", "mapping_version": 1, "rule": "p1"},
                       # a governed result names its definition and provenance (step J)
                       "definition": {"key": "fill_rate", "version": 1},
                       "provenance": {"source": "wms", "mapping_version": 1},
                       "is_complete": True, "evidence": {}})


async def test_review7_a_governed_answer_has_one_path_and_no_model_drawn_card(monkeypatch):
    """Codex's seventh review of Gate 2 step M: the draft's own KPI card said 99.9% while the
    result said 91.2%, and the legacy guard could withhold a valid result. A governed run now
    shows the structured result only, with no model-drawn card."""
    from app.services.analytics_agent import metric_tools

    async def served(_tool, _scope, _args):
        return _served_fill_rate(0.912)

    monkeypatch.setattr(metric_tools, "run", served)
    calls = [{"id": "m1", "name": "get_metric",
              "args": {"metric": "fill rate", "start": "2026-12-21", "end": "2026-12-21"}},
             {"id": "k1", "name": "show_kpis",
              "args": {"labels": ["Fill rate"], "values": ["99.9%"]}}]
    answer = CapturingModel(script=[AIMessage(content="", tool_calls=calls),
                                    AIMessage(content="Fill rate was 99.9%, from 4,321 lines.")],
                            seen=[], messages=[], bound=[])
    result, _asked, _row = await _ask(monkeypatch, _scores(), answer=answer,
                                      question="what was fill rate at Brighton yesterday?",
                                      glossary={"metrics": ("fill rate",)},
                                      # a Brighton person with Brighton selected: the executor
                                      # checks this scope before the governed tool (step J)
                                      data_scope=_BRIGHTON)
    assert result.answer.startswith("Fill rate at BRI, 2026-12-21: 91.2%")
    assert "99.9" not in result.answer and "4,321" not in result.answer
    assert result.blocks == () and result.evidence is None


async def test_review8_a_card_only_first_draft_is_nudged_to_read_the_metric(monkeypatch):
    """Codex's eighth review of Gate 2 step M: a first draft that only drew a card used up the
    second draft, so the metric was never read."""
    from app.services.analytics_agent import metric_tools

    async def served(_tool, _scope, _args):
        return _served_fill_rate(0.912)

    monkeypatch.setattr(metric_tools, "run", served)
    card = [{"id": "k1", "name": "show_kpis", "args": {"labels": ["Fill rate"], "values": ["99%"]}}]
    read = [{"id": "m1", "name": "get_metric",
             "args": {"metric": "fill rate", "start": "2026-12-21", "end": "2026-12-21"}}]
    answer = CapturingModel(script=[AIMessage(content="", tool_calls=card),
                                    AIMessage(content="Here it is."),
                                    AIMessage(content="", tool_calls=read),
                                    AIMessage(content="Done.")],
                            seen=[], messages=[], bound=[])
    result, _asked, _row = await _ask(monkeypatch, _scores(), answer=answer,
                                      question="what was fill rate at Brighton yesterday?",
                                      glossary={"metrics": ("fill rate",)},
                                      # a Brighton person with Brighton selected: the executor
                                      # checks this scope before the governed tool (step J)
                                      data_scope=_BRIGHTON)
    assert result.retries == 1
    assert result.answer.startswith("Fill rate at BRI, 2026-12-21: 91.2%")
