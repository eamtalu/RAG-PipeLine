"""Chunk 255: the bell for a person's own watches, ticked by default, and quiet hours (program
step 3, slice 4b).

The owner's decisions of 29 Nov 2026: a person's own watch can ring their Teams bell; the tick
is on when a watch or a routine is made; each person sets their own quiet hours, and what
happens inside them is held and delivered when they end, oldest first, at most 10; what exists
today stays as it is.

Pinned here
-----------
    a watch rings      only for an event that is an alert, once, for its owner, when ticked
    never              a change that is not an alert, a "just show it" watch, an unticked one
    ticked             a new watch and a new routine, unless the person unticks
    a reminder         rings as "is due", not as "has run"
    quiet hours        the person's own; equal times and half a range are refused
    held               queued inside quiet hours: hold_until is their end, in the customer's
                       time zone, also across midnight and across a clock change
    released           delivery leaves a held row alone until then; 12 held send the 10 newest
    not expired        a row held longer than 12 hours is still sent
"""
import uuid
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import delete, select

from app.config.database import async_session
from app.persistence.models.customer import Customer
from app.persistence.models.task import TeamsTask
from app.persistence.models.teams_binding import TeamsTenantBinding
from app.persistence.models.teams_notification import TeamsNotification
from app.persistence.models.tenant_site import TenantSite
from app.persistence.models.watch import Watch
from app.services import preferences
from app.services.access.people import users
from app.services.preferences import areas
from app.services.tasks import commands as task_commands
from app.services.tasks import store as task_store
from app.services.teams import bell, quiet_hours, signal_release
from app.services.teams.contracts import Command, QuestionJob
from app.services.teams.mirror import InMemoryMirrorWriter
from app.services.watchlist import mirror as watch_mirror
from app.services.watchlist import runner as watch_runner
from app.services.watchlist import store as watch_store

CC = "test_c255"
TENANT = "tenant-255"
TZ = ZoneInfo("Europe/London")
NOW = datetime(2026, 11, 30, 10, 0, tzinfo=timezone.utc)  # a Monday, 10:00 in London
SUPER = users.Actor.system("superadmin")
ALERT_FROM_AT_RISK = {"rule": "tier_from", "tier": "at_risk"}


async def _wipe() -> None:
    async with async_session() as s:
        for model in (TeamsNotification, TeamsTask, Watch):
            await s.execute(delete(model).where(model.customer_code == CC))
        await s.execute(delete(TeamsTenantBinding).where(TeamsTenantBinding.customer_code == CC))
        await s.execute(delete(Customer).where(Customer.customer_code == CC))
        await s.commit()


@pytest.fixture(autouse=True)
async def _customer():
    await _wipe()
    async with async_session() as s:
        s.add(Customer(customer_code=CC, display_name="C255", timezone="Europe/London"))
        s.add(TenantSite(customer_code=CC, site_id="BRI", name="Brighton", sort_order=1))
        s.add(TeamsTenantBinding(tenant_id=TENANT, customer_code=CC, enabled=True))
        await s.commit()
        # no welcome bell (chunk 262): these tests count the bells of routines and watches alone
        await users.create_user(s, CC, "u-sam", actor=SUPER, now=NOW, send_welcome=False, change=users.UserChange(
            display_name="Sam Super", role_code="supervisor", site_ids=("BRI",)))
        await s.commit()
    yield
    await _wipe()


async def _watch(alert: dict | None = None, **over) -> uuid.UUID:
    async with async_session() as db:
        watch, _ = await watch_store.add(
            db, CC, owner_object_id="u-sam", owner_name="Sam Super", kind="delivery",
            entity_id=f"D-{uuid.uuid4().hex[:6]}", entity_ref={}, label="D-48213 · Hove Deli",
            site_id="BRI", alert=alert or ALERT_FROM_AT_RISK, until=None, via="tab", now=NOW, **over)
        watch.last_status = "on_track"
        await db.commit()
        return watch.id


async def _check(watch_id, status: str, summary: str = "31 of 36 lines picked", *, at=NOW) -> bool:
    async with async_session() as db:
        watch = await db.get(Watch, watch_id)
        wrote = await watch_runner.apply(db, watch, watch_runner.Assessment(status, {}, summary),
                                         now=at, settle=timedelta(0))
        await db.commit()
        # chunk 275: the tick mirrors the owner's row next, which releases the event's alert
        await watch_mirror.mirror_user(db, InMemoryMirrorWriter(), CC, watch.owner_object_id, now=at)
        return wrote


async def _source_written(subject_ids: list[str]) -> None:
    """The routines row now holds these runs, as the tasks mirror would report (chunk 275)."""
    async with async_session() as db:
        await signal_release.release_alerts(db, CC, kinds=signal_release.RUN_KINDS,
                                            subject_ids=subject_ids)
        await db.commit()


async def _ledger() -> list[TeamsNotification]:
    async with async_session() as db:
        return list((await db.execute(select(TeamsNotification).where(
            TeamsNotification.customer_code == CC).order_by(TeamsNotification.created_at))).scalars())


def _job(kind: str, payload: dict) -> QuestionJob:
    return QuestionJob(job_id=f"j-{uuid.uuid4()}", tenant_id=TENANT, customer_code=CC,
                       conversation_id="c", sender_object_id="u-sam", sender_name="Sam Super",
                       question="x", source="tab", site_id="BRI",
                       command=Command(kind=kind, by="u-sam", payload=payload))


class _Poster:
    def __init__(self):
        self.posted: list[dict] = []

    async def post(self, payload: dict) -> bell.Handed:
        self.posted.append(payload)
        return bell.Handed("sent")


# ================================================================ 1. a watch rings the bell

async def test_a_watch_rings_its_owner_once_for_an_alert_and_says_what_changed():
    watch_id = await _watch()
    assert await _check(watch_id, "at_risk", "31 of 36 lines picked\nleaves 13:10")
    rows = await _ledger()
    assert [(r.object_id, r.kind, r.title, r.text, r.tab, r.status) for r in rows] == [
        ("u-sam", "watch_alert", "D-48213 · Hove Deli", "31 of 36 lines picked", "watchlist", "queued")]
    # the same status seen again is no new event, so nothing more is queued
    assert not await _check(watch_id, "at_risk")
    assert len(await _ledger()) == 1


async def test_a_change_that_is_no_alert_a_show_only_watch_and_an_unticked_one_stay_silent():
    # needs_look is below the tier the person asked to be told from
    below = await _watch({"rule": "tier_from", "tier": "left_behind"})
    assert await _check(below, "at_risk")
    show_only = await _watch({"rule": "show_only"})
    assert await _check(show_only, "at_risk")
    unticked = await _watch(notify_bell=False)
    assert await _check(unticked, "at_risk")
    assert await _ledger() == []


# ================================================================ 2. ticked by default

async def test_a_new_watch_is_ticked_and_its_card_says_so():
    watch_id = await _watch()
    async with async_session() as db:
        watch = await db.get(Watch, watch_id)
        assert watch.notify_bell is True
        assert watch_mirror.card(watch, TZ)["notify_bell"] is True


async def test_the_tick_of_a_watch_is_changed_with_its_alert_and_left_alone_otherwise():
    from app.services.watchlist import commands as watch_commands

    watch_id = await _watch()
    change = {"watch_id": str(watch_id), "action": "set_alert", "alert": ALERT_FROM_AT_RISK}
    out = await watch_commands.run(_job("watch_update", {**change, "notify_bell": False}),
                                   mirror=InMemoryMirrorWriter(), now=NOW)
    assert out.text.endswith("· Teams bell off")
    # a change that does not carry the tick, as an older page sends it, leaves it as it is
    out = await watch_commands.run(_job("watch_update", change), mirror=InMemoryMirrorWriter(), now=NOW)
    assert "Teams bell" not in out.text
    async with async_session() as db:
        assert (await db.get(Watch, watch_id)).notify_bell is False


async def test_a_new_routine_is_ticked_unless_the_person_unticks():
    routine = {"kind": "schedule", "title": "Open picks", "query_text": "how many picks are open",
               "when": {"kind": "recurring", "weekdays": [0, 1, 2, 3, 4], "time": "14:00"}}
    await task_commands.run(_job("task_create", routine), mirror=InMemoryMirrorWriter(), now=NOW)
    await task_commands.run(_job("task_create", {**routine, "title": "Quiet one", "notify_bell": False}),
                            mirror=InMemoryMirrorWriter(), now=NOW)
    async with async_session() as db:
        ticked = {t.title: t.notify_bell for t in await task_store.list_for_owner(db, CC, "u-sam")}
    assert ticked == {"Open picks": True, "Quiet one": False}


async def test_a_reminder_that_is_due_says_so_and_does_not_claim_it_ran():
    from app.services.tasks import runner as task_runner

    due = NOW + timedelta(hours=1)
    reminder = {"kind": "reminder", "title": "Check Route 14", "note": "ask Dan about the van",
                "when": {"kind": "once", "at": due.isoformat()}}
    await task_commands.run(_job("task_create", reminder), mirror=InMemoryMirrorWriter(), now=NOW)
    async with async_session() as db:
        task = (await task_store.list_for_owner(db, CC, "u-sam"))[0]
        await task_runner.fire(db, task, now=due, tz=TZ, run_query=None, enqueue=None,
                               catch_up=timedelta(hours=6))
        await db.commit()
    assert [(r.kind, r.title, r.text) for r in await _ledger()] == [
        ("reminder_due", "Check Route 14", "ask Dan about the van")]


# ================================================================ 3. quiet hours are the person's own

def test_quiet_hours_belong_to_a_person_and_must_be_a_real_range():
    assert areas.holders("notify") == ("user",)
    assert areas.defaults("notify") == {"quiet_from": None, "quiet_to": None}
    assert areas.validate("notify", {"quiet_from": "18:00", "quiet_to": "07:00"}) == {
        "quiet_from": "18:00", "quiet_to": "07:00"}
    with pytest.raises(ValueError, match="belongs to a person"):
        areas.validate("notify", {"quiet_from": "18:00", "quiet_to": "07:00"}, "role")
    with pytest.raises(ValueError, match="same time"):
        areas.validate("notify", {"quiet_from": "18:00", "quiet_to": "18:00"})
    with pytest.raises(ValueError, match="both"):
        areas.validate("notify", {"quiet_from": "18:00", "quiet_to": None})
    with pytest.raises(ValueError):
        areas.validate("notify", {"quiet_from": "25:00", "quiet_to": "07:00"})


@pytest.mark.parametrize("now_local, quiet, expected_local", [
    ("2026-11-30 22:30", ("18:00", "07:00"), "2026-12-01 07:00"),  # evening: tomorrow morning
    ("2026-11-30 06:00", ("18:00", "07:00"), "2026-11-30 07:00"),  # early morning: today
    ("2026-11-30 12:00", ("18:00", "07:00"), None),                # daytime: not held
    ("2026-11-30 13:30", ("13:00", "14:00"), "2026-11-30 14:00"),  # a lunch hour
    ("2026-11-30 14:00", ("13:00", "14:00"), None),                # the end itself is not quiet
    ("2026-11-30 22:30", (None, None), None),                      # no quiet hours
    # the night the clocks go forward (28 Mar 2027): 07:00 summer time is 06:00 UTC
    ("2027-03-27 22:30", ("18:00", "07:00"), "2027-03-28 07:00"),
])
def test_the_end_of_quiet_hours_in_the_customers_time_zone(now_local, quiet, expected_local):
    def local(text: str) -> datetime:
        return datetime.strptime(text, "%Y-%m-%d %H:%M").replace(tzinfo=TZ)

    found = quiet_hours.end_of_quiet(local(now_local).astimezone(timezone.utc), *quiet, TZ)
    assert found == (local(expected_local).astimezone(timezone.utc) if expected_local else None)
    assert found is None or found.tzinfo is not None


# ================================================================ 4. held, then released

async def _set_quiet(quiet_from: str | None, quiet_to: str | None) -> None:
    async with async_session() as db:
        await preferences.save(db, CC, "user", "u-sam", "notify",
                               {"quiet_from": quiet_from, "quiet_to": quiet_to}, by="u-sam", now=NOW)
        await db.commit()


async def test_inside_quiet_hours_a_notification_waits_for_their_end_and_then_goes_out():
    await _set_quiet("18:00", "07:00")
    watch_id = await _watch()
    night = datetime(2026, 11, 30, 22, 30, tzinfo=timezone.utc)
    morning = datetime(2026, 12, 1, 7, 0, tzinfo=timezone.utc)
    assert await _check(watch_id, "at_risk", at=night)
    assert [(r.status, r.hold_until) for r in await _ledger()] == [("queued", morning)]
    poster = _Poster()
    # one minute before the end nothing is handed over; at the end it is
    assert await bell.deliver_pending(poster, now=morning - timedelta(minutes=1), only=[CC]) == {}
    assert poster.posted == []
    assert await bell.deliver_pending(poster, now=morning, only=[CC]) == {"sent": 1}
    assert [p["kind"] for p in poster.posted] == ["watch_alert"]


async def test_outside_quiet_hours_nothing_is_held():
    await _set_quiet("18:00", "07:00")
    watch_id = await _watch()
    assert await _check(watch_id, "at_risk", at=NOW)
    assert [r.hold_until for r in await _ledger()] == [None]


async def test_of_twelve_held_the_ten_newest_go_out_oldest_first_and_two_are_closed():
    await _set_quiet("18:00", "07:00")
    night = datetime(2026, 11, 30, 19, 0, tzinfo=timezone.utc)
    morning = datetime(2026, 12, 1, 7, 0, tzinfo=timezone.utc)
    async with async_session() as db:
        for n in range(12):
            await bell.queue(db, CC, object_id="u-sam", kind="routine_ran", subject_id=f"run-{n:02d}",
                             title=f"Routine {n:02d}", text="done", tab="routines",
                             now=night + timedelta(minutes=n))
        await db.commit()
    await _source_written([f"run-{n:02d}" for n in range(12)])
    poster = _Poster()
    counts = await bell.deliver_pending(poster, now=morning, only=[CC])
    assert counts == {"sent": 10, "skipped": 2}
    assert [p["title"] for p in poster.posted] == [f"Routine {n:02d}" for n in range(2, 12)]
    closed = [r for r in await _ledger() if r.status == "skipped"]
    assert [r.title for r in closed] == ["Routine 00", "Routine 01"]
    assert all("10" in (r.error or "") for r in closed)


async def test_a_notification_held_longer_than_twelve_hours_is_still_sent():
    await _set_quiet("18:00", "07:00")
    evening = datetime(2026, 11, 30, 18, 0, tzinfo=timezone.utc)
    morning = datetime(2026, 12, 1, 7, 0, tzinfo=timezone.utc)  # 13 hours later
    async with async_session() as db:
        await bell.queue(db, CC, object_id="u-sam", kind="routine_ran", subject_id="run-late",
                         title="Open picks", text="42", tab="routines", now=evening)
        await db.commit()
    await _source_written(["run-late"])
    assert await bell.deliver_pending(_Poster(), now=morning, only=[CC]) == {"sent": 1}
