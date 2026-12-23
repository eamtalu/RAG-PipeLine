"""Chunk 424: a person schedules a published review with New review on the Triggers page in Teams.

The owner's rules (23 Dec 2026), each a test below:
- The reviews are fixed and published: a Daily review and a Weekly review, with the sections
  Stock, Deliveries and Handhelds; nobody changes what they read.
- A person picks one, a site they can access, the time and, for a Weekly review, the weekday.
- The full flow: the command from Teams saves the routine, the scheduler fires it at that time,
  and the brief is in the person's Results row.
"""

from __future__ import annotations

import json
import re
import uuid
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select

from app.config.database import async_session
from app.persistence.models.access import AuditEvent
from app.persistence.models.customer import Customer
from app.persistence.models.task import TeamsTask
from app.persistence.models.tenant_site import TenantSite
from app.services.access.people import users
from app.services.analytics_agent.weekly_review_routine import WeeklyReviewRoutine
from app.services.logspace_cleanup import purge_logspace
from app.persistence.models.teams_test_mode import TeamsTestMode
from app.services.tasks import commands, reviews, specs, templates
from app.services.tasks import runner as tasks_runner
from app.services.teams.command_outcome import Refused
from app.services.teams.commands import IN_TEST, run_command
from app.services.teams.contracts import Command, QuestionJob
from app.services.teams.mirror import InMemoryMirrorWriter
from tests.company_fixtures import enabled_company

CC = "review424"
TEST_SPACE = "review424t"
SAM = "u-sam-424"
PAT = "u-pat-424"
LONDON = ZoneInfo("Europe/London")
#: Wednesday 23 Dec 2026, 10:00 in London (winter: London is UTC)
NOW = datetime(2026, 12, 23, 10, 0, tzinfo=timezone.utc)
SUPER = users.Actor.system("superadmin")


@pytest.fixture
async def tenant():
    for space in (CC, TEST_SPACE):
        async with async_session() as db:
            await purge_logspace(db, space)
    async with async_session() as db:
        db.add(Customer(customer_code=CC, name=f"{CC} probe", timezone="Europe/London"))
        await db.commit()
        db.add(enabled_company(CC))
        db.add_all([TenantSite(customer_code=CC, site_id="BRI", name="Brighton", sort_order=1),
                    TenantSite(customer_code=CC, site_id="LON", name="London", sort_order=2)])
        await db.commit()
        await users.create_user(db, CC, SAM, actor=SUPER, now=NOW, send_welcome=False,
                                change=users.UserChange(display_name="Sam", role_code="supervisor",
                                                        site_ids=("BRI",)))
        await users.create_user(db, CC, PAT, actor=SUPER, now=NOW, send_welcome=False,
                                change=users.UserChange(display_name="Pat", role_code="picker",
                                                        site_ids=("BRI",)))
        await db.commit()
    yield
    for space in (CC, TEST_SPACE):
        async with async_session() as db:
            await purge_logspace(db, space)


def _schedule(payload: dict, sender: str = SAM) -> QuestionJob:
    return QuestionJob(job_id=f"j-{uuid.uuid4()}", tenant_id="t", customer_code=CC,
                       conversation_id="c", sender_object_id=sender, sender_name="Sam",
                       question="review_create", source="tab", site_id="BRI",
                       command=Command(kind="review_create", by="Sam", payload=payload))


async def _tasks() -> list[TeamsTask]:
    async with async_session() as db:
        return list((await db.execute(select(TeamsTask).where(
            TeamsTask.customer_code == CC))).scalars())


def _refused_metrics(line: str, section: str) -> set[str]:
    """The metrics a section line refuses, whatever their order and whether the line says "not
    available" first (Codex P10); any other wording of a part fails the test."""
    assert line.startswith(f"{section}: "), line
    body = line[len(section) + 2:].removeprefix("not available: ")
    parts = [re.fullmatch(r"(\w+) (?:is not defined yet|has no source for this period)", part)
             for part in body.split("; ")]
    assert all(parts), line
    return {part.group(1) for part in parts}


def test_the_published_reviews_are_a_daily_and_a_weekly_review_with_fixed_sections():
    assert reviews.catalog() == [
        {"period": "day", "title": "Daily review", "sections": ["Stock", "Deliveries", "Handhelds"],
         "has_weekday": False},
        {"period": "week", "title": "Weekly review",
         "sections": ["Stock", "Deliveries", "Handhelds"], "has_weekday": True},
    ]


async def test_a_weekly_review_is_saved_for_the_site_weekday_and_time_picked(tenant):
    outcome = await commands.run(_schedule({"period": "week", "site_id": "BRI", "time": "16:00",
                                            "weekday": 4}), mirror=InMemoryMirrorWriter(), now=NOW)
    [task] = await _tasks()
    # Friday 25 Dec 16:00 London, every Friday, about Brighton only, Sam's own
    assert task.title == "Weekly review" and task.kind == "schedule"
    assert task.when == {"kind": "recurring", "weekdays": [4], "time": "16:00"}
    assert task.next_fire_at == datetime(2026, 12, 25, 16, 0, tzinfo=timezone.utc)
    assert task.site_id == "BRI" and task.site_ids == ["BRI"] and task.owner_object_id == SAM
    # what it reads is the published review's, never the person's
    assert task.source == {"workflow": "weekly_review", "period": "week",
                           "stock_metrics": list(reviews.STOCK_METRICS),
                           "task_tool": dict(reviews.TASK_TOOL)}
    assert task.created_via == "new_review"
    assert outcome.text.startswith("added to your routines · ") and "Weekly review" in outcome.text
    [block] = outcome.blocks
    assert block["undo"] == {"task_id": str(task.id), "action": "delete"}
    async with async_session() as db:
        actions = list((await db.execute(select(AuditEvent.action).where(
            AuditEvent.customer_code == CC, AuditEvent.subject_id == str(task.id)))).scalars())
    assert actions == ["task.created.review"]


async def test_a_daily_review_runs_every_day_at_the_time_picked(tenant):
    await commands.run(_schedule({"period": "day", "site_id": "BRI", "time": "06:30"}),
                       mirror=InMemoryMirrorWriter(), now=NOW)
    [task] = await _tasks()
    assert task.title == "Daily review" and task.source["period"] == "day"
    assert task.when == {"kind": "recurring", "weekdays": [0, 1, 2, 3, 4, 5, 6], "time": "06:30"}
    assert task.next_fire_at == datetime(2026, 12, 24, 6, 30, tzinfo=timezone.utc)


@pytest.mark.parametrize("payload, reason", [
    ({"period": "week", "site_id": "LON", "time": "16:00", "weekday": 4}, "outside your sites"),
    ({"period": "week", "site_id": "XYZ", "time": "16:00", "weekday": 4}, "outside your sites"),
    ({"period": "week", "site_id": "all", "time": "16:00", "weekday": 4}, "one site"),
    ({"period": "week", "time": "16:00", "weekday": 4}, "one site"),
    ({"period": "week", "site_id": "BRI", "time": "16:00"}, "weekday"),
    ({"period": "week", "site_id": "BRI", "time": "16:00", "weekday": 7}, "weekday"),
    ({"period": "day", "site_id": "BRI", "time": "06:30", "weekday": 1}, "every day"),
    ({"period": "month", "site_id": "BRI", "time": "06:30"}, "the Daily review or the Weekly review"),
    ({"period": "day", "site_id": "BRI", "time": "25:00"}, "time"),
    ({"period": "day", "site_id": "BRI"}, "time"),
])
async def test_a_review_that_could_not_run_as_picked_is_refused_and_nothing_is_saved(
        tenant, payload, reason):
    with pytest.raises(Refused, match=reason):
        await commands.run(_schedule(payload), mirror=InMemoryMirrorWriter(), now=NOW)
    assert await _tasks() == []


async def test_a_person_who_may_not_ask_cannot_schedule_a_review(tenant):
    with pytest.raises(Refused):
        await commands.run(_schedule({"period": "day", "site_id": "BRI", "time": "06:30"},
                                     sender=PAT), mirror=InMemoryMirrorWriter(), now=NOW)
    assert await _tasks() == []


async def test_the_generic_form_still_cannot_make_a_review(tenant):
    """Only the published review's own command saves one, so no form can change its clock."""
    with pytest.raises(Refused, match="with New review"):
        await commands.run(QuestionJob(
            job_id="j-form", tenant_id="t", customer_code=CC, conversation_id="c",
            sender_object_id=SAM, sender_name="Sam", question="task_create", source="tab",
            site_id="BRI", command=Command(kind="task_create", by="Sam", payload={
                "kind": "schedule", "title": "Weekly review",
                "source": {"workflow": "weekly_review", "period": "week"},
                "when": {"kind": "recurring", "weekdays": [4], "time": "16:00"}})),
            mirror=InMemoryMirrorWriter(), now=NOW)


async def test_the_library_row_offers_the_published_reviews(tenant):
    async with async_session() as db:
        row = await templates.company_payload(db, CC, now=NOW)
    assert row["reviews"] == reviews.catalog()


async def test_a_review_scheduled_in_teams_fires_and_its_brief_is_in_results(tenant):
    """The full flow: Sam picks the Daily review for Brighton at 06:30; at 06:30 the scheduler
    fires it through the real review workflow, and Sam's Results row holds the brief."""
    mirror = InMemoryMirrorWriter()
    await commands.run(_schedule({"period": "day", "site_id": "BRI", "time": "06:30"}),
                       mirror=mirror, now=NOW)
    at = datetime(2026, 12, 24, 6, 30, tzinfo=timezone.utc)
    fired = await tasks_runner.tick(mirror, run_query=None, run_workflow=WeeklyReviewRoutine(
        async_session, clock=lambda: at), now=at, only=[CC])
    assert fired == {CC: 1}
    [results] = [json.loads(env.payload_json) for (pk, sk), env in mirror.items.items()
                 if sk == f"USER#{SAM}#TASK_RUNS"]
    [run] = results["runs"]
    assert run["title"] == "Daily review" and run["outcome"] == "sent", run
    # the brief of 23 Dec for Brighton, each fixed section answered for the metrics the published
    # review names. Nothing is mapped for this space, so each figure is refused: "not defined yet"
    # on a fresh dictionary, "no source" where a developer's dictionary already publishes it
    # (Codex P9). The published path, with a real figure, is chunk 418's
    # test_a_saved_weekly_review_reads_a_published_metric_through_tick.
    lines = run["text"].splitlines()
    assert lines[0] == "Daily review, BRI, 2026-12-23", run["text"]
    assert len(lines) >= 4, run["text"]
    for line, section, metrics in zip(lines[1:4], ("Stock", "Deliveries", "Handhelds"), (
            {"fill_rate", "short_lines"}, {"deliveries_on_time", "deliveries_went"},
            {"handhelds_offline_minutes", "handhelds_site_wide_outages"})):
        assert _refused_metrics(line, section) == metrics, run["text"]
    [task] = await _tasks()
    assert task.next_fire_at == datetime(2026, 12, 25, 6, 30, tzinfo=timezone.utc)


async def test_a_review_is_refused_while_the_person_looks_at_test_data(tenant):
    """Codex P8: review_create acts on data, so the dispatcher refuses it in Test as it does
    task_create; otherwise a person in Test would book a recurring review on live data."""
    async with async_session() as db:
        db.add(Customer(customer_code=TEST_SPACE, name=f"{TEST_SPACE} probe",
                        timezone="Europe/London"))
        await db.commit()
        db.add(TeamsTestMode(customer_code=CC, user_object_id=SAM, test_space=TEST_SPACE,
                             company="701", started_at=NOW))
        await db.commit()
    with pytest.raises(Refused, match=IN_TEST):
        await run_command(_schedule({"period": "day", "site_id": "BRI", "time": "06:30"}))
    assert await _tasks() == []


#: Sunday 25 Oct 2026 in London: the clocks go back at 02:00 BST, so 01:00-02:00 happens twice
UTC = timezone.utc


def test_a_clock_time_that_happens_twice_fires_once_at_its_first_occurrence():
    """Codex P8: a time that happens twice is booked at its first occurrence, and never in the
    past: made at the second 01:15, a daily 01:30 is booked for tomorrow, not for the first
    01:30 that already passed; and a firing at the first 01:30 is not repeated at the second."""
    daily = {"kind": "recurring", "weekdays": list(range(7)), "time": "01:30"}
    second_quarter_past_one = datetime(2026, 10, 25, 1, 15, tzinfo=UTC)
    assert specs.next_fire(daily, second_quarter_past_one, LONDON) == datetime(
        2026, 10, 26, 1, 30, tzinfo=UTC)
    first_half_past_one = datetime(2026, 10, 25, 0, 30, tzinfo=UTC)
    assert specs.next_fire(daily, first_half_past_one, LONDON) == datetime(
        2026, 10, 26, 1, 30, tzinfo=UTC)
    # before it, the first occurrence is the one booked
    assert specs.next_fire(daily, datetime(2026, 10, 25, 0, 0, tzinfo=UTC), LONDON) == (
        first_half_past_one)
