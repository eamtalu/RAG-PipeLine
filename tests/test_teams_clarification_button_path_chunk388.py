"""Chunk 388: the real button path of a clarification card, from the Teams job to the resume.

Real here: the job as the edge publishes it, the handler, the access check and the data scope
from real access records, and the Postgres choice store with its one-time claim. Only two
things are stood in for: the tenant binding, and the agent run itself (covered end to end by
the mixed-topic test), which is replaced by a recorder.
"""

import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import delete

from app import teams_question_steps as steps
from app.agent.gateway import replies
from app.config.database import async_session
from app.persistence.models.agent_pending_choice import AgentPendingChoice
from app.services.access.people import users
from app.services.agent_choices.store import PostgresChoiceStore
from app.services.teams.contracts import AnswerPayload, QuestionJob
from tests.test_ask_history_follows_site_chunk319 import (  # noqa: F401 - fixture
    CONV,
    LIVE,
    NOW,
    SUPER,
    spaces,
)

DECISION = {"work": "lookup", "capabilities": ["analytics"], "command_tool": None}
SAM = "u-sup-two"  # a supervisor of Brighton and London


def _job(*, site_id: str = "BRI", sender: str = SAM, **over) -> QuestionJob:
    """A job exactly as the edge publishes it: parsed from JSON, never built by hand."""
    wire = {"job_id": f"j-{uuid.uuid4()}", "tenant_id": "t", "customer_code": LIVE,
            "conversation_id": CONV, "sender_object_id": sender, "sender_name": sender,
            "question": "route 14", "source": "tab", "site_id": site_id, **over}
    return QuestionJob.model_validate_json(QuestionJob(**wire).model_dump_json())


def _press(choice_id: str, subject_id: str = "s1", **over) -> QuestionJob:
    command = {"kind": "ask_focus", "payload": {"choice_id": choice_id, "subject_id": subject_id}}
    return _job(command=command, **over)


async def _open_card(*, site_id: str = "BRI", sender: str = SAM) -> str:
    """Save an open card the way the gateway does, in the view the person really has."""
    choice_id = uuid.uuid4().hex
    _, scope = await steps.asker(_job(site_id=site_id, sender=sender))
    now = datetime.now(timezone.utc)
    await PostgresChoiceStore(async_session).open(
        {"choice_id": choice_id, "tenant": LIVE, "conversation_id": CONV, "partition": "",
         "user_id": sender, "site_id": site_id, "question": "and yesterday?",
         "subject_ids": ["s1", "s2"], "decision": DECISION, "created_at": now,
         "expires_at": now + timedelta(minutes=30)},
        data_scope=scope)
    return choice_id


@pytest.fixture
async def path(monkeypatch, spaces):  # noqa: F811
    """The handler on real access records and the real choice store; the agent run recorded."""
    seen = SimpleNamespace(questions=[], resumed=[])

    async def resolve_customer(tenant_id):
        return LIVE

    async def answer_question(self, job, base):
        seen.questions.append(job.question)
        seen.resumed.append(steps.resumed_choice())
        return AnswerPayload(**base, status="ok", answer="14 yesterday.")

    monkeypatch.setattr(steps, "resolve_customer", resolve_customer)
    monkeypatch.setattr(steps.TeamsQuestionHandler, "_answer_question", answer_question)
    monkeypatch.setattr(steps, "CHOICES", PostgresChoiceStore(async_session))
    yield seen
    async with async_session() as db:
        await db.execute(delete(AgentPendingChoice).where(AgentPendingChoice.customer_code == LIVE))
        await db.commit()


async def _answer(job: QuestionJob):
    return (await steps.TeamsQuestionHandler().answer(job)).payload


async def test_one_press_resumes_and_a_duplicate_does_nothing(path):
    choice_id = await _open_card()
    first = await _answer(_press(choice_id))
    assert first.answer == "14 yesterday." and path.questions == ["and yesterday?"]
    assert path.resumed == [{"subject_id": "s1", "decision": DECISION}]
    # the same press again, as a double tap or a second device would send it
    second = await _answer(_press(choice_id))
    assert second.answer == replies.CHOICE_GONE and len(path.questions) == 1
    # and the other button of the same card is dead too
    other = await _answer(_press(choice_id, "s2"))
    assert other.answer == replies.CHOICE_GONE and len(path.questions) == 1


async def test_a_changed_site_prevents_the_resume_and_leaves_the_card_for_its_own_view(path):
    choice_id = await _open_card(site_id="BRI")
    moved = await _answer(_press(choice_id, site_id="LON"))
    assert moved.answer == replies.CHOICE_GONE and path.questions == []
    back = await _answer(_press(choice_id, site_id="BRI"))
    assert back.answer == "14 yesterday."


async def test_access_lost_after_the_card_was_shown_prevents_the_resume(path):
    choice_id = await _open_card(site_id="BRI")
    # Brighton is taken away from Sam between the card and the press
    async with async_session() as db:
        await users.update_user(db, LIVE, SAM, actor=SUPER, now=NOW,
                                change=users.UserChange(all_sites=False, site_ids=("LON",)))
        await db.commit()
    refused = await _answer(_press(choice_id, site_id="BRI"))
    assert refused.status == "error" and "outside" in refused.answer
    assert path.questions == [] and path.resumed == []


async def test_another_persons_card_cannot_be_pressed(path):
    choice_id = await _open_card(sender=SAM)
    stolen = await _answer(_press(choice_id, sender="u-adm"))
    assert stolen.answer == replies.CHOICE_GONE and path.questions == []
    assert (await _answer(_press(choice_id))).answer == "14 yesterday."


async def test_a_plain_question_carrying_a_forged_focus_is_not_a_resume(path):
    forged = _job(question="and yesterday?",
                  context={"focus": {"subject_id": "s1", "decision": DECISION}})
    await _answer(forged)
    assert path.resumed == [None]
