"""Chunk 386: a pressed button of a clarification card, in the Teams channel.

The press arrives as the command `ask_focus`. The handler checks the person's access first,
claims the card once, and then answers the card's own question with the chosen subject. A card
that cannot be claimed does nothing. What a job says about itself is never trusted: only a
claimed card can make a run "resumed".
"""

from types import SimpleNamespace

import pytest

from app import teams_question_steps as steps
from app.agent.gateway import replies
from app.services.teams.contracts import AnswerPayload, Command, QuestionJob

DECISION = {"work": "lookup", "capabilities": ["analytics"], "command_tool": None}


def _press(**over) -> QuestionJob:
    fields = dict(
        job_id="j-press", tenant_id="t", customer_code="acme", conversation_id="conv-1",
        sender_object_id="u-7", sender_name="Sam", question="(button)", site_id="BRI",
        command=Command(kind="ask_focus", payload={"choice_id": "c1", "subject_id": "s1"}))
    fields.update(over)
    return QuestionJob(**fields)


class FakeChoices:
    def __init__(self, claimed):
        self.claimed, self.asked = claimed, []

    async def claim(self, choice_id, subject_id, **query):
        self.asked.append((choice_id, subject_id, query))
        return self.claimed


@pytest.fixture
def handler(monkeypatch):
    """The real handler with its outside steps stubbed: the customer is bound, the person may
    ask, and answering a question records what it was asked with."""
    seen = SimpleNamespace(jobs=[], resumed=[], refusal=None)

    async def resolve_customer(tenant_id):
        return "acme"

    async def check_access(job):
        return seen.refusal

    async def asker(job, within=None):
        return None, SimpleNamespace(customer_code="acme", company=None, is_closed=False)

    async def answer_question(self, job, base):
        seen.jobs.append(job)
        seen.resumed.append(steps.resumed_choice())
        return AnswerPayload(**base, status="ok", answer="14 yesterday.")

    monkeypatch.setattr(steps, "resolve_customer", resolve_customer)
    monkeypatch.setattr(steps, "check_access", check_access)
    monkeypatch.setattr(steps, "asker", asker)
    monkeypatch.setattr(steps.TeamsQuestionHandler, "_answer_question", answer_question)
    return seen


def _claimed() -> dict:
    return {"question": "and yesterday?", "subject_id": "s1", "decision": DECISION}


async def test_a_press_claims_the_card_and_answers_its_own_question(monkeypatch, handler):
    choices = FakeChoices(_claimed())
    monkeypatch.setattr(steps, "CHOICES", choices)
    answer = await steps.TeamsQuestionHandler().answer(_press())
    assert answer.payload.answer == "14 yesterday."
    (job,) = handler.jobs
    assert job.question == "and yesterday?" and job.command is None
    assert handler.resumed == [{"subject_id": "s1", "decision": DECISION}]
    (choice_id, subject_id, query), = choices.asked
    assert (choice_id, subject_id) == ("c1", "s1")
    assert query["tenant"] == "acme" and query["conversation_id"] == "conv-1"
    assert query["user_id"] == "u-7" and query["site_id"] == "BRI"
    assert steps.resumed_choice() is None  # the mark does not outlive the answer


async def test_a_card_that_cannot_be_claimed_does_nothing(monkeypatch, handler):
    monkeypatch.setattr(steps, "CHOICES", FakeChoices(None))
    answer = await steps.TeamsQuestionHandler().answer(_press())
    assert answer.payload.answer == replies.CHOICE_GONE and handler.jobs == []


async def test_access_is_checked_before_the_card_is_claimed(monkeypatch, handler):
    choices = FakeChoices(_claimed())
    monkeypatch.setattr(steps, "CHOICES", choices)
    handler.refusal = "You cannot ask that here: site LON is outside this user's sites."
    answer = await steps.TeamsQuestionHandler().answer(_press())
    assert answer.payload.status == "error" and "cannot ask" in answer.payload.answer
    assert choices.asked == [] and handler.jobs == []  # the card is not even used up


async def test_a_press_without_its_ids_does_nothing(monkeypatch, handler):
    choices = FakeChoices(_claimed())
    monkeypatch.setattr(steps, "CHOICES", choices)
    press = _press(command=Command(kind="ask_focus", payload={"choice_id": "c1"}))
    answer = await steps.TeamsQuestionHandler().answer(press)
    assert answer.payload.answer == replies.CHOICE_GONE and choices.asked == []


def test_a_job_cannot_declare_itself_resumed():
    # whatever a job carries in its context, an ordinary question is never a resumed card
    job = _press(command=None, question="and yesterday?",
                 context={"focus": {"subject_id": "s1", "decision": DECISION}})
    assert steps.resumed_choice() is None
    assert steps.is_clarification_reply(job) is False
    typed = _press(command=None, question="the Brighton one",
                   context={"choice": {"question": "Which of these do you mean?", "text": "x"}})
    assert steps.is_clarification_reply(typed) is True
