"""Chunk 330: a conversation gets a short title once, after its first answer.

Edge step 142 (Ask redesign, SPEC section 3) lists conversations by a short name, such as
"Products short today", not the raw first question ("whcih products were short today"). The
backend writes it once, after the first answer, with one small model call, into the conversation's
existing `title` column and mirrors the history again. A failed or slow call keeps a tidied form of
the question; a title the person renamed later is never overwritten.

    short title    at most 48 characters, sentence case, no quotes and no closing full stop
"""

import asyncio
import uuid
from datetime import datetime, timezone

import pytest
from sqlalchemy import delete, select

from app.config.database import async_session
from app.persistence.models.teams_conversation import TeamsConversation
from app.persistence.repositories.teams_repository import TeamsConversationRepository
from app.services.teams import titles


def test_a_reply_is_tidied_into_a_title():
    assert titles.clean_title('"Products short today."', "q") == "Products short today"
    assert titles.clean_title("Title: top pickers this week\nmore", "q") == "Top pickers this week"
    assert titles.clean_title("", "which products were short today?") == "Which products were short today"
    # the model writes Title Case even when asked for sentence case; codes and acronyms stay
    assert titles.clean_title("Products Short Today", "q") == "Products short today"
    assert titles.clean_title("Login Activity for Company 920", "q") == "Login activity for company 920"
    assert titles.clean_title("Late Vans on Route BRI04", "q") == "Late vans on route BRI04"


def test_the_fallback_is_the_question_tidied_and_cut_at_a_word():
    assert titles.fallback_title("  which products were short today?  ") == "Which products were short today"
    long = "show me every product that was short on any release this week at every site we have"
    out = titles.fallback_title(long)
    assert len(out) <= titles.MAX_TITLE_CHARS and out.endswith("…") and " " not in out[-2:]


async def test_the_title_comes_from_one_small_model_call():
    asked: list[str] = []

    async def invoke(prompt: str) -> str:
        asked.append(prompt)
        return "Products short today"

    out = await titles.short_title("whcih products were short today", "8 products were short today.", invoke=invoke)
    assert out == "Products short today"
    assert len(asked) == 1 and "whcih products were short today" in asked[0] and "8 products" in asked[0]


async def test_a_failed_slow_or_rambling_call_keeps_the_question():
    async def fails(prompt: str) -> str:
        raise RuntimeError("provider down")

    async def slow(prompt: str) -> str:
        await asyncio.sleep(1)
        return "Never"

    async def rambles(prompt: str) -> str:
        return "Here is a short title for the conversation that you asked me to write for you today"

    question = "how many picks today"
    assert await titles.short_title(question, "", invoke=fails) == "How many picks today"
    assert await titles.short_title(question, "", invoke=slow, timeout_seconds=0.05) == "How many picks today"
    assert await titles.short_title(question, "", invoke=rambles) == "How many picks today"


@pytest.fixture
async def conversation():
    customer, conversation_id = f"t330-{uuid.uuid4().hex[:6]}", f"tab:T:u:{uuid.uuid4().hex[:6]}"
    now = datetime.now(timezone.utc)
    async with async_session() as db:
        await TeamsConversationRepository(db).touch_conversation(
            customer, conversation_id, sender_object_id="u-330", title="whcih products were short today",
            site_id=None, now=now)
    yield customer, conversation_id
    async with async_session() as db:
        await db.execute(delete(TeamsConversation).where(TeamsConversation.customer_code == customer))
        await db.commit()


async def _title(customer: str, conversation_id: str) -> str:
    async with async_session() as db:
        row = (await db.execute(select(TeamsConversation).where(
            TeamsConversation.customer_code == customer,
            TeamsConversation.conversation_id == conversation_id))).scalar_one()
        return row.title


async def test_the_short_title_replaces_the_question_once(conversation):
    customer, conversation_id = conversation
    async with async_session() as db:
        changed = await TeamsConversationRepository(db).try_set_title(
            customer, conversation_id, was="whcih products were short today", title="Products short today")
    assert changed is True
    assert await _title(customer, conversation_id) == "Products short today"


async def test_a_title_changed_since_is_never_overwritten(conversation):
    customer, conversation_id = conversation
    async with async_session() as db:
        repo = TeamsConversationRepository(db)
        assert await repo.try_set_title(customer, conversation_id, was="whcih products were short today", title="Mine") is True
        assert await repo.try_set_title(customer, conversation_id, was="whcih products were short today", title="Later") is False
    assert await _title(customer, conversation_id) == "Mine"


async def test_only_the_first_answer_of_a_conversation_starts_the_title(monkeypatch):
    from app import teams_question_steps as steps
    from app.services.teams.contracts import AnswerPayload, QuestionJob

    started: list[str] = []

    async def fake_retitle(customer_code, conversation_id, *, question, headline, invoke, after=None):
        started.append(f"{conversation_id}|{question}|{headline}")
        return True

    monkeypatch.setattr(titles, "retitle_conversation", fake_retitle)
    # no model is built in a test: CI has no provider keys
    monkeypatch.setattr(steps, "title_model_call", lambda: (lambda prompt: None))
    monkeypatch.setattr(steps, "_MIRROR", [None])
    customer, me = f"t330-{uuid.uuid4().hex[:6]}", f"u-{uuid.uuid4().hex[:6]}"
    conversation_id = f"tab:T:{me}:k1"
    now = datetime.now(timezone.utc)

    def job(job_id: str, question: str) -> QuestionJob:
        return QuestionJob(job_id=job_id, tenant_id="t", customer_code=customer, conversation_id=conversation_id,
                           sender_object_id=me, sender_name="Jo", question=question, site_id=None, source="tab")

    payload = AnswerPayload(job_id="j1", conversation_id=conversation_id, status="ok",
                            answer="**8 products were short today.** Mushroom was the biggest gap.", blocks=[],
                            asked_at=now, answered_at=now, data_as_of=None, provisional=False)
    try:
        await steps.record_exchange(job("j1", "whcih products were short today"), payload)
        await steps.record_exchange(job("j2", "and yesterday?"), payload.model_copy(update={"job_id": "j2"}))
        await asyncio.sleep(0.05)
        assert started == [f"{conversation_id}|whcih products were short today|8 products were short today."]
    finally:
        from app.persistence.models.teams_conversation_turn import TeamsConversationTurn
        async with async_session() as db:
            await db.execute(delete(TeamsConversationTurn).where(TeamsConversationTurn.customer_code == customer))
            await db.execute(delete(TeamsConversation).where(TeamsConversation.customer_code == customer))
            await db.commit()
