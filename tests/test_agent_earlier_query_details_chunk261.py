"""Chunk 261: an earlier answer is replayed with the data call behind it (person, measure,
period), its result withheld as stale, so a follow-up is read in the light of the earlier
question and the answer still comes from data fetched in this turn.

Found on 29 and 30 Nov 2026: after "give me the login statistics of this user Ongard Prachasuk in
past 10 days", the follow-ups "and yesterday?" and "same for Harry Worrel" were answered from
memory with invented figures (0 of 10 and 3 of 10 right), and "logins per user per day for the
last month" was written about Ongard alone (10 of 10). With the earlier data call replayed, in a
comparison of 10 runs each: 5 of 10, 10 of 10, and about everyone in 8 of 10. The owner chose
this change on 30 Nov 2026, keeping old results out of the evidence (chunk 260).

Pinned here
-----------
    found          the data calls of an earlier answer come from its own run record (by job id,
                   for the same customer); drawing, actions, failures and calls with no
                   arguments are left out; at most three per answer
    replayed       an answer with data calls is replayed as the calls, a stale note in place of
                   each result, then the answer; a call to a tool this run does not offer is
                   left out; an answer without data calls is replayed as before
    not evidence   figures in a new answer are never vouched for by a replayed call
"""
import uuid
from datetime import datetime, timezone

import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from sqlalchemy import delete

from app.agent.runtime.grounded import EARLIER_RESULT_NOTE, history_as_messages
from app.config.database import async_session
from app.persistence.models.agent_trace import AgentTrace
from app.persistence.models.customer import Customer
from app.persistence.models.teams_conversation_turn import TeamsConversationTurn
from app.persistence.repositories.teams_repository import TeamsConversationRepository
from app.services.teams.memory import ConversationMemory
from tests import test_analytics_agent_chunk124 as base
from tests.agent_helpers import analytics_runtime, ask
from tests.golden import plant

CC = "test_c261"
OTHER = "test_c261b"
ONGARD = {"days": 10, "user": "OPRACHASUK", "grain": "day", "company": "915"}


def _call(name: str, args: dict, *, ok: bool = True, namespace: str = "analytics") -> dict:
    return {"namespace": namespace, "name": name, "args": args, "result": "{}", "ms": 5, "ok": ok}


def _trace(cc: str, request_id: str, calls: list[dict]) -> AgentTrace:
    now = datetime.now(timezone.utc)
    return AgentTrace(
        trace_id=uuid.uuid4().hex, request_id=request_id, customer_code=cc, principal_id="u",
        principal_kind="user", profile="analytics", profile_version="v", code_version="c",
        model="m", conversation_type="personal", status="ok", stop_reason="end_turn",
        started_at=now, finished_at=now, duration_ms=1, iterations=1, retries=0, question="q",
        answer="a", guards=[], tool_calls=calls, withheld_figures=[])


async def _wipe() -> None:
    async with async_session() as db:
        for cc in (CC, OTHER):
            await db.execute(delete(AgentTrace).where(AgentTrace.customer_code == cc))
            await db.execute(delete(TeamsConversationTurn).where(TeamsConversationTurn.customer_code == cc))
            await db.execute(delete(Customer).where(Customer.customer_code == cc))
        await db.commit()


@pytest.fixture
async def _customers():
    await _wipe()
    async with async_session() as db:
        db.add_all([Customer(customer_code=CC, display_name="C261"),
                    Customer(customer_code=OTHER, display_name="C261b")])
        await db.commit()
    yield
    await _wipe()


# ==================================================== 1. found in the run records


async def test_an_earlier_answer_carries_the_data_calls_of_its_own_run(_customers):
    conv = f"conv-{uuid.uuid4()}"
    async with async_session() as db:
        repo = TeamsConversationRepository(db)
        await repo.append_exchange(conv, CC, question="logins of Ongard, past 10 days",
                                   answer="Ongard was active.", job_id="job-ongard")
        await repo.append_exchange(conv, CC, question="hello", answer="Hello.", job_id="job-hello")
        db.add(_trace(CC, "job-ongard", [
            _call("describe_releases", {}),                       # no arguments: no person, period
            _call("wms_activity", ONGARD),
            _call("aggregate_releases", {"day": "today"}, ok=False),  # failed
            _call("show_table", {"title": "x"}, namespace="presentation"),
            _call("propose_reminder", {"title": "x"}, namespace="actions"),
        ]))
        # the same job id under another customer is never read
        db.add(_trace(OTHER, "job-hello", [_call("wms_activity", {"user": "SOMEONE"})]))
        await db.commit()
        turns = await ConversationMemory(db, max_turns=6).history(conv, CC)
    assert [(t["role"], t["content"]) for t in turns] == [
        ("user", "logins of Ongard, past 10 days"), ("assistant", "Ongard was active."),
        ("user", "hello"), ("assistant", "Hello.")]
    assert turns[1]["data_calls"] == [{"name": "wms_activity", "args": ONGARD}]
    assert "data_calls" not in turns[0] and "data_calls" not in turns[3]


async def test_at_most_the_last_three_data_calls_of_an_answer_are_kept(_customers):
    conv = f"conv-{uuid.uuid4()}"
    async with async_session() as db:
        await TeamsConversationRepository(db).append_exchange(conv, CC, question="q", answer="a", job_id="job-many")
        db.add(_trace(CC, "job-many", [_call("wms_activity", {"days": n}) for n in range(1, 6)]))
        await db.commit()
        turns = await ConversationMemory(db, max_turns=6).history(conv, CC)
    assert [c["args"]["days"] for c in turns[1]["data_calls"]] == [3, 4, 5]


# ==================================================== 2. replayed to the model


def test_an_answer_with_data_calls_is_replayed_as_the_calls_a_stale_note_and_the_answer():
    history = [{"role": "user", "content": "logins of Ongard, past 10 days"},
               {"role": "assistant", "content": "Ongard was active.",
                "data_calls": [{"name": "wms_activity", "args": ONGARD},
                               {"name": "trace", "args": {"key": "user"}}]}]
    messages = history_as_messages(history, offered=frozenset({"wms_activity"}))
    assert [type(m) for m in messages] == [HumanMessage, AIMessage, ToolMessage, AIMessage]
    assert messages[1].tool_calls[0]["name"] == "wms_activity" and messages[1].tool_calls[0]["args"] == ONGARD
    assert messages[2].content == EARLIER_RESULT_NOTE and messages[2].tool_call_id == messages[1].tool_calls[0]["id"]
    assert messages[3].content == "Ongard was active."
    # the stale note carries no figure, so it can never become evidence for a number
    assert not any(ch.isdigit() for ch in EARLIER_RESULT_NOTE)


def test_an_answer_without_data_calls_and_a_call_not_offered_are_replayed_as_before():
    history = [{"role": "user", "content": "hi"},
               {"role": "assistant", "content": "Hello.",
                "data_calls": [{"name": "logspace_search", "args": {"q": "x"}}]}]
    plain = [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "Hello."}]
    assert [type(m) for m in history_as_messages(history, offered=frozenset({"wms_activity"}))] == [HumanMessage, AIMessage]
    assert [type(m) for m in history_as_messages(plain)] == [HumanMessage, AIMessage]


# ==================================================== 3. never evidence


@pytest.fixture
async def _tenant():
    await plant.register_analytics_tenant(base.CC)
    await plant.plant_analytics_facts(base.CC)
    yield
    await plant.wipe_analytics(base.CC)


async def test_the_model_sees_the_earlier_call_and_a_new_answer_still_needs_its_own_data(_tenant):
    history = [{"role": "user", "content": "which products were short?"},
               {"role": "assistant", "content": "Two items were short.",
                "data_calls": [{"name": "aggregate_releases", "args": {"where": ["shortfall<0"]}}]}]
    # both drafts answer with a figure and read nothing: the replayed call must not vouch for it
    model = base._scripted(AIMessage(content="Yesterday 1,001 units were short."),
                           AIMessage(content="Yesterday 1,001 units were short."))
    result = await ask(analytics_runtime(base.CC, model=model), "and yesterday?", history)
    assert model.seen[0][:4] == ["SystemMessage", "HumanMessage", "AIMessage", "ToolMessage"]
    assert result["stop_reason"] == "withheld" and "1,001" not in result["answer"].split("them:")[0]
    assert result["tool_calls"] == []
