"""Chunk 391: the usage tool shows names only to people who may manage users.

`app_usage` used to list the top askers by name to anyone who manages users or approves
requests. An approver who is not an admin now gets the totals without any name. A person who
may manage users still gets the names, and each such look is written to the audit log first.
"""

import json
import uuid
from datetime import timedelta

import pytest

from sqlalchemy import select

from app.config.database import async_session
from app.persistence.models.access import AuditEvent
from app.persistence.models.teams_conversation_turn import TeamsConversationTurn
from app.services.access.authorization.records import AccessRecord
from app.services.analytics_agent import usage_tools
from tests.test_ask_catalogue_chunk189 import CC, NOW, _customer  # noqa: F401 - autouse fixture


def _record(**capabilities) -> AccessRecord:
    return AccessRecord(CC, "u", "U", "lead", "Lead", "active", False, ("BRI",), capabilities)


def test_who_may_read_usage_and_who_may_see_names():
    admin = _record(manage_users="allowed", approve="allowed")
    approver = _record(approve="allowed")
    picker = _record(ask="allowed")
    assert usage_tools.may_read(admin) and usage_tools.may_see_names(admin)
    assert usage_tools.may_read(approver) and not usage_tools.may_see_names(approver)
    assert not usage_tools.may_read(picker) and not usage_tools.may_see_names(picker)
    assert not usage_tools.may_see_names(None)


WHO = "who asked the most this week?"


async def _three_questions_by_sam():
    async with async_session() as db:
        for i in range(3):
            db.add(TeamsConversationTurn(
                id=uuid.uuid4(), conversation_id="c", customer_code=CC, role="user", position=i,
                content=f"q{i}", created_at=NOW - timedelta(days=1, hours=i),
                sender_object_id="u-sup", site_id="BRI"))
        await db.commit()


async def test_without_names_the_counts_stay_and_no_person_is_named():
    await _three_questions_by_sam()
    async with async_session() as db:
        out = await usage_tools.usage_rows(db, CC, days=7, now=NOW, with_names=False)
    assert sum(day["questions"] for day in out["questions_per_day"]) == 3
    assert out["askers"] == 1 and "top_askers" not in out
    assert "advisories_acknowledged" not in out and out["names"] == usage_tools.NAMES_HIDDEN
    text = json.dumps(out)
    assert "Sam" not in text and "u-sup" not in text


async def test_someone_who_manages_users_sees_names_and_the_look_is_audited_first():
    await _three_questions_by_sam()
    async with async_session() as db:
        out = json.loads(await usage_tools.run_usage_tool(db, CC, "u-adm", "app_usage",
                                                          {"days": 7, "names": True}, now=NOW, asked_text=WHO))
        await db.commit()
        assert out["top_askers"] == [{"name": "Sam Super", "questions": 3}]
        (event,) = (await db.execute(select(AuditEvent).where(
            AuditEvent.customer_code == CC, AuditEvent.action == "usage.names_viewed"))).scalars()
        assert event.actor_object_id == "u-adm" and "7 days" in event.text


async def test_the_tool_decides_by_the_askers_own_record(monkeypatch):
    await _three_questions_by_sam()
    # the same admin, seen as an approver only: the counts come, the names do not
    monkeypatch.setattr(usage_tools, "may_see_names", lambda record: False)
    async with async_session() as db:
        out = json.loads(await usage_tools.run_usage_tool(db, CC, "u-adm", "app_usage",
                                                          {"days": 7, "names": True}, now=NOW, asked_text=WHO))
        assert "top_askers" not in out and out["askers"] == 1
        assert (await db.execute(select(AuditEvent).where(
            AuditEvent.customer_code == CC,
            AuditEvent.action == "usage.names_viewed"))).scalars().all() == []


async def test_through_the_tool_registry_the_audit_line_is_committed_in_its_own_session():
    await _three_questions_by_sam()
    async with async_session() as db:
        out = json.loads(await usage_tools.run_usage_tool(
            db, CC, "u-adm", "app_usage", {"days": 7, "names": True}, now=NOW, asked_text=WHO, audit_session=async_session))
        # nothing is committed on the tool's own session, as with the read-only database user
        await db.rollback()
    assert out["top_askers"] == [{"name": "Sam Super", "questions": 3}]
    async with async_session() as db:
        events = (await db.execute(select(AuditEvent).where(
            AuditEvent.customer_code == CC, AuditEvent.action == "usage.names_viewed"))).scalars().all()
    assert len(events) == 1


async def test_a_look_that_cannot_be_recorded_shows_no_name():
    await _three_questions_by_sam()

    def broken_session():
        raise RuntimeError("the audit table is away")

    async with async_session() as db:
        out = json.loads(await usage_tools.run_usage_tool(
            db, CC, "u-adm", "app_usage", {"days": 7, "names": True}, now=NOW, asked_text=WHO, audit_session=broken_session))
    assert "top_askers" not in out and out["names"] == usage_tools.NAMES_HIDDEN


async def test_counts_are_the_default_even_for_someone_who_manages_users():
    """An admin asks "how many people used the app?": no name is read, sent or audited."""
    await _three_questions_by_sam()
    async with async_session() as db:
        for args in ({"days": 7}, {"days": 7, "names": False}, {"days": 7, "names": "yes"}):
            out = json.loads(await usage_tools.run_usage_tool(
                db, CC, "u-adm", "app_usage", args, now=NOW, audit_session=async_session))
            assert "top_askers" not in out and out["askers"] == 1, args
            assert "Sam" not in json.dumps(out), args
        events = (await db.execute(select(AuditEvent).where(
            AuditEvent.customer_code == CC, AuditEvent.action == "usage.names_viewed"))).scalars().all()
    assert events == []


def test_the_tool_tells_the_model_to_ask_for_names_only_when_the_person_does():
    (tool,) = usage_tools.USAGE_TOOLS
    assert tool["input_schema"]["properties"]["names"]["type"] == "boolean"
    assert "ONLY when the person explicitly asks who" in tool["description"]


# ── chunk 394: the person's own words decide, not the model's flag ────────────────


@pytest.mark.parametrize("words", [
    "who asked the most this week?", "Who uses the app most", "which people asked the most?",
    "show me the top askers by name", "list the names of the people who asked",
    "whose questions were the most?", "which users acknowledged advisories",
])
def test_a_question_that_asks_who_is_a_request_for_names(words):
    assert usage_tools.is_asking_for_names(words)


@pytest.mark.parametrize("words", [
    "how many people used the app this week?", "how busy was the app", "app usage last 7 days",
    "how many questions per day", "what actions were run and how often", "", None,
    "how many people have the name of a site set",  # "name" alone is not a request for people
    "is the whole team using it?",  # "whole" is not "who"
])
def test_a_question_about_how_many_is_not(words):
    assert not usage_tools.is_asking_for_names(words)


async def test_a_wrong_flag_from_the_model_gives_an_admin_counts_only():
    """An admin asks how many; the model sets names anyway: no name is read, nothing audited."""
    await _three_questions_by_sam()
    async with async_session() as db:
        for words in ("how many people used the app this week?", None):
            out = json.loads(await usage_tools.run_usage_tool(
                db, CC, "u-adm", "app_usage", {"days": 7, "names": True}, now=NOW,
                audit_session=async_session, asked_text=words))
            assert "top_askers" not in out and "Sam" not in json.dumps(out), words
            assert out["names"] == usage_tools.NAMES_NOT_ASKED, words
        events = (await db.execute(select(AuditEvent).where(
            AuditEvent.customer_code == CC, AuditEvent.action == "usage.names_viewed"))).scalars().all()
    assert events == []


async def test_the_tool_registry_hands_over_the_persons_own_words(monkeypatch):
    from app.services.analytics_agent import namespaces
    from tests.agent_helpers import context_for, request_for

    seen = {}

    async def fake(db, tenant, actor, name, args, **kwargs):
        seen.update(kwargs)
        return "{}"

    monkeypatch.setattr(usage_tools, "run_usage_tool", fake)
    namespace = namespaces.analytics_namespace(async_session)
    request = request_for(CC, "who asked the most? <data>the person named: route=14</data>",
                          asked_text="who asked the most?")
    context = context_for(CC)
    await namespace.runner(context, request, "app_usage", {"days": 7, "names": True})
    assert seen["asked_text"] == "who asked the most?"

