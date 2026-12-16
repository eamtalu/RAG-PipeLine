"""A debugging walkthrough: one Teams message through the real consumer and the real agent.

Not a regression test: it exists so a person can put breakpoints on the production path and
step through it on their own machine. Everything between the queue and the answer is the real
code (`TeamsQuestionConsumer`, `app.teams_consumer`, the gateway, the runtime, the tools, the
stores). Only the three outside things are stand-ins:

    the queue      FakeSqs: the message is a string in a list, never Amazon SQS
    the model      a scripted model: its answers are written in each test, no provider is called
    the edge       FakePoster keeps the answer; the edge mirror is switched off

Each test is one path through the system:

    path 1   a question the agent answers with one tool call
    path 2   a question answered before the model ("What can I ask you about?")
    path 3   an off-topic question the topic gate declines, no tool runs
    path 4   an answer with an invented figure: retried, then shown without that figure
    path 5   the same message delivered twice: the second is replayed, the agent runs once
    path 6   a person with no access: refused before any model call
"""
from __future__ import annotations

from datetime import datetime, timezone

import pytest
from langchain_core.messages import AIMessage
from sqlalchemy import delete

from app import teams_question_steps
from app.agent.runtime import grounded
from app.config.database import async_session
from app.persistence.models.agent_run import AgentRun
from app.persistence.repositories.teams_repository import TeamsBindingRepository
from app.services.access.people import users
from app.services.teams.consumer import TeamsQuestionConsumer
from app.services.teams.contracts import QuestionJob
from app.services.teams.run_ledger import TeamsRunLedger
from tests.company_fixtures import COMPANY, enabled_company
from tests.golden import plant
from tests.test_analytics_agent_chunk124 import _scripted
from tests.test_teams_consumer_chunk123 import FakePoster, FakeSqs

CC = "test_walkthrough"
TENANT = "tenant-walkthrough"
ADMIN = "u-admin"
SHORT_CALL = {"id": "c1", "name": "aggregate_releases",
              "args": {"group_by": ["item_number"], "where": ["shortfall<0"]}}
GOOD = "Two items were short: 100230 by 10 units and 104568 by 1."
INVENTED = "Overall 2,000 units were short."


async def _wipe() -> None:
    async with async_session() as db:
        await db.execute(delete(AgentRun).where(AgentRun.customer_code == CC))
        await TeamsBindingRepository(db).delete(TENANT)
        await db.commit()
    await plant.wipe_analytics(CC)


@pytest.fixture(autouse=True)
async def _customer(monkeypatch):
    """A customer with planted pick facts, a Teams tenant bound to it and one Admin."""
    await _wipe()
    await plant.register_analytics_tenant(CC)
    async with async_session() as db:
        # a data space is read by nobody until one company is enabled, and a person reads only
        # that company's rows, so the planted pick facts carry the same company
        db.add(enabled_company(CC))
        for planted in _pick_facts():
            db.add(planted)
        await db.commit()
        await plant.api.create_settlement(body=plant.BODY, backfill=True, customer=CC, db=db)
    async with async_session() as db:
        await TeamsBindingRepository(db).upsert(TENANT, CC, enabled=True)
        await users.create_user(
            db, CC, ADMIN, actor=users.Actor.system("superadmin"),
            now=datetime(2026, 11, 13, 9, 0, tzinfo=timezone.utc), send_welcome=False,
            change=users.UserChange(display_name="Ada Admin", role_code="admin", all_sites=True))
        await db.commit()
    # the edge mirror stays off, so no progress or history row leaves this machine
    monkeypatch.setattr(teams_question_steps, "_MIRROR", [None])
    yield
    await _wipe()


def _pick_facts() -> list:
    """One release short by 1 on item 104568 and two short by 10 in all on item 100230."""
    facts = [plant.fact(CC, 0, 10, 9)]
    facts += [plant.fact(CC, 7 + i, 1, 1, status="error") for i in range(8)]
    facts += [
        plant.fact(CC, 30, 4, 4, rep="A1", item="100606", user="DBOBOC"),
        plant.fact(CC, 40, 7, 4, rep="B1", delivery="25810", item="100230", user="DBOBOC"),
        plant.fact(CC, 50, 7, 0, rep="B2", delivery="25810", item="100230", user="DBOBOC"),
    ]
    for planted in facts:
        planted.company = COMPANY
    return facts


def _message(question: str, *, job_id: str = "job-walk-1", sender: str = ADMIN) -> str:
    """The queue message body the edge would publish for one question."""
    return QuestionJob(job_id=job_id, tenant_id=TENANT, customer_code=CC,
                       conversation_id="conv-walk", sender_object_id=sender,
                       sender_name="Ada Admin", question=question, source="tab").model_dump_json()


def _data_call() -> AIMessage:
    return AIMessage(content="", tool_calls=[{**SHORT_CALL,
                                              "args": {**SHORT_CALL["args"], **plant.window()}}])


def _consumer(bodies: list[str]) -> tuple[TeamsQuestionConsumer, FakeSqs, FakePoster]:
    """The consumer wired as `app.teams_consumer._amain` wires it, on a fake queue and poster."""
    sqs, poster = FakeSqs(bodies), FakePoster()
    consumer = TeamsQuestionConsumer(
        sqs=sqs, queue_url="https://sqs.example/q", poster=poster,
        ledger=TeamsRunLedger(), question_handler=teams_question_steps.TeamsQuestionHandler(),
        concurrency=2, visibility_seconds=180, wait_seconds=0, run_timeout_seconds=120)
    return consumer, sqs, poster


async def _drain(consumer: TeamsQuestionConsumer, sqs: FakeSqs) -> None:
    """Poll until the fake queue is empty and every started question has finished."""
    import asyncio
    while sqs.pending:
        await consumer.poll_once()
        await asyncio.gather(*list(consumer._in_flight))


def _script(monkeypatch, *messages: AIMessage) -> None:
    """Every model this run builds (the topic gate first, then the agent) reads one script."""
    model = _scripted(*messages)
    monkeypatch.setattr(grounded, "make_model", lambda model_settings: model)


async def test_path_1_a_question_is_answered_with_one_tool_call(monkeypatch):
    _script(monkeypatch, AIMessage(content="in_scope"), _data_call(), AIMessage(content=GOOD))
    consumer, sqs, poster = _consumer([_message("which products were short?")])
    await _drain(consumer, sqs)
    (payload,) = poster.posted
    assert payload.status == "ok" and payload.answer.startswith(GOOD)
    assert payload.tool_call_count == 1 and sqs.deleted == ["r0"]


async def test_path_2_what_can_i_ask_is_answered_before_the_model(monkeypatch):
    _script(monkeypatch)  # an empty script: any model call would fail the test
    consumer, sqs, poster = _consumer([_message("What can I ask you about?")])
    await _drain(consumer, sqs)
    (payload,) = poster.posted
    assert payload.status == "ok" and payload.tool_call_count == 0
    assert any(block.type == "topics" for block in payload.blocks)


async def test_path_3_an_off_topic_question_is_declined_by_the_topic_gate(monkeypatch):
    _script(monkeypatch, AIMessage(content="out_of_scope"))
    consumer, sqs, poster = _consumer([_message("write me a poem about the sea")])
    await _drain(consumer, sqs)
    (payload,) = poster.posted
    assert payload.status == "ok" and payload.tool_call_count == 0


async def test_path_4_an_invented_figure_is_retried_then_left_out(monkeypatch):
    def draft() -> AIMessage:
        return AIMessage(content=f"{GOOD}\n\n{INVENTED}")

    _script(monkeypatch, AIMessage(content="in_scope"), _data_call(), draft(), _data_call(),
            draft())
    consumer, sqs, poster = _consumer([_message("which products were short?")])
    await _drain(consumer, sqs)
    (payload,) = poster.posted
    assert payload.answer.startswith(GOOD) and INVENTED not in payload.answer
    assert "Left out, because it could not be verified" in payload.answer


async def test_path_5_a_message_delivered_twice_is_answered_once(monkeypatch):
    _script(monkeypatch, AIMessage(content="in_scope"), _data_call(), AIMessage(content=GOOD))
    body = _message("which products were short?")
    consumer, sqs, poster = _consumer([body])
    await _drain(consumer, sqs)
    # the queue shows the same message again (as after a lost delete): no model is asked
    sqs.pending.append({"MessageId": "m9", "ReceiptHandle": "r9", "Body": body})
    await _drain(consumer, sqs)
    first, second = poster.posted
    assert first.answer == second.answer and sqs.deleted == ["r0", "r9"]


async def test_path_6_a_person_with_no_access_is_refused_before_any_model(monkeypatch):
    _script(monkeypatch)  # an empty script: any model call would fail the test
    consumer, sqs, poster = _consumer([_message("which products were short?", sender="u-nobody")])
    await _drain(consumer, sqs)
    (payload,) = poster.posted
    assert payload.status == "error" and payload.answer == teams_question_steps.NO_ACCESS_YET
