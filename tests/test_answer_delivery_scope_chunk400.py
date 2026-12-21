"""Chunk 400: a fresh answer is sent only while its data scope is still the recipient's.

The delivery check of a fresh Teams answer compares the company and the sites the answer was
built within with the recipient's access at sending time, not only their Ask permission at the
selected view. Losing one contributing site blocks the send, even while Ask still works.
"""

from types import SimpleNamespace

import pytest

from app import teams_question_steps as steps
from app.config.database import async_session
from app.services.access.people import users
from app.services.teams.contracts import AnswerPayload, QuestionJob
from tests.test_ask_history_follows_site_chunk319 import (  # noqa: F401 - fixture
    CONV,
    LIVE,
    NOW,
    SUPER,
    spaces,
)

TWO = "u-sup-two"  # a Supervisor of Brighton and London


def _job(site_id: str | None = None, sender: str = TWO) -> QuestionJob:
    return QuestionJob(job_id="j-400", tenant_id="t", customer_code=LIVE, conversation_id=CONV,
                       sender_object_id=sender, sender_name=sender, question="picks open?",
                       source="tab", site_id=site_id)


async def _set_sites(object_id: str, sites: tuple[str, ...]) -> None:
    async with async_session() as db:
        await users.update_user(db, LIVE, object_id, actor=SUPER, now=NOW,
                                change=users.UserChange(site_ids=sites))
        await db.commit()


# ── the comparison itself ───────────────────────────────────────────────────


async def test_the_answer_records_the_company_and_sites_it_was_built_within(spaces):  # noqa: F811
    _, scope = await steps.asker(_job())
    built = steps.built_for(scope)
    assert built == {"company": scope.company, "all_sites": False, "site_ids": ["BRI", "LON"]}


async def test_losing_one_contributing_site_blocks_the_send_while_ask_still_works(spaces):  # noqa: F811
    _, scope = await steps.asker(_job())
    built = steps.built_for(scope)
    await _set_sites(TWO, ("BRI",))
    assert await steps.check_access(_job()) is None  # Ask at the selected view still works
    refusal = await steps.TeamsQuestionHandler()._delivery_refusal(_job(), built)
    assert refusal is not None and "LON" in refusal  # by name where the space names its sites


async def test_an_answer_still_within_access_is_sent(spaces):  # noqa: F811
    _, scope = await steps.asker(_job())
    assert await steps.TeamsQuestionHandler()._delivery_refusal(_job(), steps.built_for(scope)) is None
    # gaining a site changes nothing for an answer built without it
    _, brighton = await steps.asker(_job("BRI"))
    assert await steps.TeamsQuestionHandler()._delivery_refusal(
        _job("BRI"), steps.built_for(brighton)) is None


async def test_another_company_in_use_blocks_the_send(spaces):  # noqa: F811
    _, scope = await steps.asker(_job())
    built = {**steps.built_for(scope), "company": "999"}
    refusal = await steps.TeamsQuestionHandler()._delivery_refusal(_job(), built)
    assert refusal is not None and "999" in refusal


async def test_an_answer_built_without_data_is_checked_for_ask_only(spaces):  # noqa: F811
    assert await steps.TeamsQuestionHandler()._delivery_refusal(_job(), None) is None


# ── through the real handler step ───────────────────────────────────────────


@pytest.fixture
def stood_in(monkeypatch):
    """The real `_answer_question`; the agent run removes London from the asker mid-run."""
    seen = SimpleNamespace(recorded=[])

    async def run_agent_traced(job, history, progress=None, within=None):
        _, scope = await steps.asker(job, within)
        await _set_sites(TWO, ("BRI",))  # an Admin takes London away while the answer is made
        return {"answer": "52 picks are open across Brighton and London.", "tool_calls": [],
                "blocks": [], "built_for": steps.built_for(scope)}, "t-1"

    async def record_exchange(job, payload):
        seen.recorded.append(payload.answer)

    async def fresh(space):
        return {}

    async def no_progress_history(*args, **kwargs):
        return []

    monkeypatch.setattr(steps, "run_agent_traced", run_agent_traced)
    monkeypatch.setattr(steps, "record_exchange", record_exchange)
    monkeypatch.setattr(steps, "read_freshness", fresh)
    monkeypatch.setattr(steps, "load_history", no_progress_history)
    monkeypatch.setattr(steps, "progress_factory", lambda job: None)
    return seen


async def test_the_prepared_answer_is_not_sent_or_kept_after_a_site_was_lost(spaces, stood_in):  # noqa: F811
    base = dict(job_id="j-400", conversation_id=CONV)
    payload = await steps.TeamsQuestionHandler()._answer_question(_job(), base)
    assert isinstance(payload, AnswerPayload) and payload.status == "error"
    assert "52 picks" not in payload.model_dump_json() and stood_in.recorded == []
