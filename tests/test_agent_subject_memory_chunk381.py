"""Chunk 381: the gateway remembers each run's subject and offers the earlier ones.

After a run that read data, the gateway hands the subject to the `SubjectStore` port. Before
the classifier scores the next question of the same conversation, it loads the earlier
subjects, shortlists them and hands them to the classifier. A store that fails never costs the
person their answer. Without a conversation id (the web channel) nothing is saved or loaded.
"""

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from langchain_core.messages import AIMessage

from app.agent.gateway import run_request
from app.agent.gateway.memory import load_shortlist, remember_subject, subject_from_row, subject_row
from app.agent.gateway.shadow import ShadowClassifier
from app.agent.router.router import ModelRouter
from tests.agent_helpers import analytics_runtime, context_for, request_for
from tests.test_agent_classifier_chunk373 import CapturingModel
from tests.test_agent_focus_subjects_chunk380 import _call, _subject
from tests.test_agent_intent_chunk373 import _raw
from tests.test_agent_intent_shadow_chunk373 import (  # noqa: F401 - autouse fixture
    CC,
    PRIMARY,
    SMALL,
    _answering,
    _events,
    _settings,
    clean,
)
from tests.test_agent_model_router_chunk167 import _factory

NOW = datetime(2026, 12, 21, 10, 0, tzinfo=timezone.utc)


class MemoryStore:
    """A subject store that keeps rows in a list, newest first on reading."""

    def __init__(self, rows=()):
        self.rows = list(rows)
        self.asked: list[dict] = []

    async def save(self, row, *, data_scope):
        self.rows.append(dict(row))
        self.scopes = [*getattr(self, "scopes", []), data_scope]

    async def recent(self, **query):
        self.asked.append(query)
        return sorted(self.rows, key=lambda row: row["asked_at"], reverse=True)[: query["limit"]]


class BrokenStore:
    async def save(self, row, *, data_scope):
        raise RuntimeError("the subjects table is away")

    async def recent(self, **query):
        raise RuntimeError("the subjects table is away")


def _result(calls):
    return SimpleNamespace(trace=SimpleNamespace(tool_calls=tuple(calls)))


def _request(**fields):
    return request_for(CC, "Why did route 14 leave late?", conversation_id="conv-1",
                       site_id="LON", **fields)


# ── remembering ─────────────────────────────────────────────────────────────


async def test_a_run_that_read_data_leaves_one_subject_row():
    store, request = MemoryStore(), _request()
    context = context_for(CC)
    await remember_subject(store, context, request,
                           _result([_call("at_risk_vans", {"route": "14", "day": "2026-12-17"})]))
    (row,) = store.rows
    assert row["tenant"] == CC and row["conversation_id"] == "conv-1" and row["site_id"] == "LON"
    assert row["user_id"] == "test-user" and row["partition"] == ""
    assert row["request_id"] == context.request_id and row["subject_id"].startswith("s")
    assert row["fields"] == {"tools": "at_risk_vans", "route": "14", "day": "2026-12-17"}
    assert row["sources"] == {"route": "user_words", "day": "tool_args"}
    assert row["provenance"] == "user_words" and row["asked_at"] == context.started_at
    assert store.scopes == [request.data_scope]  # the store works out which sites it covers
    assert "Why did" not in json.dumps(row, default=str)  # no question text is stored


async def test_the_persons_own_message_is_checked_not_the_text_the_backend_added():
    # the backend appends a scope note to the text; only the person's message may confirm a field
    request = request_for(
        CC, "what about it?\n\n(This question is about route 14, the site selected.)",
        conversation_id="conv-1", site_id="LON", asked_text="what about it?")
    store = MemoryStore()
    await remember_subject(store, context_for(CC), request,
                           _result([_call("at_risk_vans", {"route": "14"})]))
    assert store.rows[0]["sources"] == {"route": "tool_args"}
    listed = await load_shortlist(MemoryStore([subject_row(
        _subject(1, route="14"), tenant=CC, conversation_id="conv-1", partition="",
        user_id="test-user")]), request, now=NOW)
    assert "the person named" not in listed.options[0].summary


async def test_nothing_is_remembered_without_a_conversation_or_without_data():
    store = MemoryStore()
    calls = [_call("at_risk_vans", {"route": "14"})]
    await remember_subject(store, context_for(CC), request_for(CC, "q"), _result(calls))
    await remember_subject(store, context_for(CC), _request(), _result([]))
    await remember_subject(store, context_for(CC), _request(), SimpleNamespace(trace=None))
    await remember_subject(None, context_for(CC), _request(), _result(calls))
    assert store.rows == []


async def test_test_mode_writes_to_its_own_part_of_the_memory():
    store = MemoryStore()
    await remember_subject(store, context_for(CC), _request(memory_partition="test:demo"),
                           _result([_call("at_risk_vans", {"route": "14"})]))
    assert store.rows[0]["partition"] == "test:demo"


async def test_a_failing_store_is_logged_and_never_raises():
    await remember_subject(BrokenStore(), context_for(CC), _request(),
                           _result([_call("at_risk_vans", {"route": "14"})]))
    assert (await load_shortlist(BrokenStore(), _request(), now=NOW)).options == ()


def test_a_subject_survives_the_trip_through_a_row():
    subject = _subject(3, route="14", day="2026-12-17")
    row = subject_row(subject, tenant=CC, conversation_id="c", partition="", user_id="u")
    assert subject_from_row(row) == subject


# ── offering the earlier subjects ───────────────────────────────────────────


async def test_the_shortlist_is_loaded_for_this_conversation_and_this_persons_scope():
    older = subject_row(_subject(1, minutes_ago=30, route="14"), tenant=CC, conversation_id="conv-1",
                        partition="", user_id="test-user")
    newer = subject_row(_subject(2, minutes_ago=2), tenant=CC, conversation_id="conv-1",
                        partition="", user_id="test-user")
    store, request = MemoryStore([older, newer]), _request()
    listed = await load_shortlist(store, request, now=NOW)
    assert [option.id for option in listed.options] == ["s1", "s2"]  # the question names route 14
    (query,) = store.asked
    assert query["tenant"] == CC and query["conversation_id"] == "conv-1"
    assert query["partition"] == "" and query["data_scope"] is request.data_scope
    assert query["limit"] == 10


async def test_no_conversation_means_no_load_at_all():
    store = MemoryStore()
    assert (await load_shortlist(store, request_for(CC, "q"), now=NOW)).options == ()
    assert (await load_shortlist(None, _request(), now=NOW)).options == ()
    assert store.asked == []


# ── through a whole run ─────────────────────────────────────────────────────


def _classifying_with(subject_id: str) -> CapturingModel:
    args = _raw(focus={subject_id: 0.9, "standalone": 0.1}, has_reference=0.9)
    call = {"id": "c1", "name": "record_scores", "args": args}
    return CapturingModel(script=[AIMessage(content="", tool_calls=[call])], seen=[],
                          messages=[], bound=[])


async def test_in_shadow_the_classifier_is_offered_the_earlier_subjects(monkeypatch):
    earlier = subject_row(_subject(7, route="14", day="2026-12-17"), tenant=CC,
                          conversation_id="conv-1", partition="", user_id="test-user")
    earlier["asked_at"] = datetime.now(timezone.utc) - timedelta(minutes=5)
    store, small = MemoryStore([earlier]), _classifying_with("s7")
    _factory(monkeypatch, {PRIMARY: _answering(), SMALL: small})
    result = await run_request(
        request_for(CC, "and the day before?", conversation_id="conv-1"),
        runtime=analytics_runtime(CC), run_settings=_settings(),
        classifier=ShadowClassifier(ModelRouter()), subject_store=store)
    assert result.answer == "Fine."
    sent = "\n".join(str(message.content) for message in small.messages)
    assert "s7: site=BRI | chosen by a tool: route=14 day=2026-12-17" in sent
    (event,) = _events(result, "intent")
    assert json.loads(event["detail"])["focus"] == "s7"
    assert len(store.rows) == 1  # the scripted answer read no data, so nothing new was saved


async def test_with_the_classifier_off_the_memory_is_not_read(monkeypatch):
    store = MemoryStore()
    _factory(monkeypatch, {PRIMARY: _answering()})
    await run_request(request_for(CC, "q", conversation_id="conv-1"), runtime=analytics_runtime(CC),
                      run_settings=_settings(mode="off"), subject_store=store)
    assert store.asked == []


async def test_a_broken_memory_never_costs_the_answer(monkeypatch):
    _factory(monkeypatch, {PRIMARY: _answering(), SMALL: _classifying_with("standalone")})
    result = await run_request(
        request_for(CC, "q", conversation_id="conv-1"), runtime=analytics_runtime(CC),
        run_settings=_settings(), classifier=ShadowClassifier(ModelRouter()),
        subject_store=BrokenStore())
    assert result.answer == "Fine."


async def test_after_losing_brighton_only_the_london_subject_reaches_the_classifier(monkeypatch):
    """The whole path with the real store: a mixed Brighton-and-London subject and a London
    one are saved; with Brighton lost, a follow-up on All sites is offered the London one only."""
    from sqlalchemy import delete

    from app.config.database import async_session
    from app.persistence.models.agent_focus_subject import AgentFocusSubject
    from app.services.agent_subjects.store import PostgresSubjectStore
    from app.services.scoped_data import DataScope

    async def wipe():
        async with async_session() as db:
            await db.execute(delete(AgentFocusSubject).where(AgentFocusSubject.customer_code == CC))
            await db.commit()

    await wipe()
    store = PostgresSubjectStore(async_session)
    recently = datetime.now(timezone.utc) - timedelta(minutes=5)
    mixed = subject_row(_subject(1, site="all", route="7"), tenant=CC, conversation_id="conv-1",
                        partition="", user_id="test-user")
    london = subject_row(_subject(2, site="LON", route="14"), tenant=CC, conversation_id="conv-1",
                         partition="", user_id="test-user")
    await store.save({**mixed, "asked_at": recently}, data_scope=DataScope(CC, site_ids=("BRI", "LON")))
    await store.save({**london, "asked_at": recently},
                     data_scope=DataScope(CC, site_ids=("BRI", "LON"), selected_site="LON"))
    small = _classifying_with("s2")
    _factory(monkeypatch, {PRIMARY: _answering(), SMALL: small})
    result = await run_request(
        request_for(CC, "what about yesterday?", conversation_id="conv-1", site_id="all",
                    data_scope=DataScope(CC, site_ids=("LON",))),
        runtime=analytics_runtime(CC), run_settings=_settings(),
        classifier=ShadowClassifier(ModelRouter()), subject_store=store)
    sent = "\n".join(str(message.content) for message in small.messages)
    assert "s2: site=LON" in sent and "route=14" in sent
    assert "s1:" not in sent and "route=7" not in sent  # the Brighton route never reaches a model
    assert result.answer == "Fine."
    await wipe()

