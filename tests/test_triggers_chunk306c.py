"""Chunk 306c: check triggers and routines choosing a Teams channel (Phase 4 Triggers, approved).

Owner, 6 Dec 2026: when a new issue of one of the four issue-based checks is found, a person's trigger
tells them (Notify me) and/or posts one card to one Teams channel they may use; severity per trigger,
High only by default; Any day or Weekdays only. Posting needs the role permission and a place on the
channel's poster list, both asked again right before every post; a failed check skips the post and
tells the owner why, without the result. One card per issue per channel; an owner's triggers on one
channel share five cards an hour. A scheduled report may post to one chosen channel; it always saves
to Results; a channel problem keeps the result and skips the post. Made-up names and values.

Pinned here
-----------
    making      the four checks only; sites inside the maker's own; a channel open to them; one of
                the two tellings; Test refused
    firing      check, severity (High only vs Medium or higher), days, company and site
    isolation   another site or another company never fires a trigger
    revoked     permission removed, taken off the list, channel rescoped, owner switched off
    duplicates  a second tick, a group on the same channel, two triggers of one owner
    cap         five cards an hour across an owner's triggers on a channel, one notice, one summary
    routines    a chosen channel, checked at saving and at sending; Results kept
    web alerts  under trigger load the web errors still reach exactly the web app channels, first
    the row     only eligible channels; what each trigger did today
"""

import uuid
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import delete, select

from app.config.database import async_session
from app.persistence.models.access import AuditEvent
from app.persistence.models.advisory import Advisory
from app.persistence.models.customer import Customer
from app.persistence.models.notification import (CustomerNotificationChannel, NotificationChannelPoster,
                                                 NotificationChannelSite, NotificationDelivery)
from app.persistence.models.notification import NotificationEvent as EventRow
from app.persistence.models.notification_group import NotificationGroup, NotificationGroupChannel
from app.persistence.models.task import TeamsTask, TeamsTaskRun
from app.persistence.models.teams_notification import TeamsNotification
from app.persistence.models.teams_trigger import TeamsTrigger, TeamsTriggerFiring
from app.persistence.models.tenant_company import ENABLED, TenantCompany
from app.persistence.models.tenant_site import TenantSite
from app.services.access.authorization import records
from app.services.access.people import users
from app.services.advisories import runner as advisory_runner
from app.services.notifications import dispatcher
from app.services.teams.command_outcome import Refused
from app.services.teams.commands import is_data_action
from app.services.teams.contracts import Command, QuestionJob
from app.services.teams.mirror import InMemoryMirrorWriter
from app.services.triggers import commands as trigger_commands
from app.services.triggers import firing, mirror as triggers_mirror

CC = "test_c306c"
UTC = ZoneInfo("UTC")
MONDAY = datetime(2026, 12, 7, 10, 15, tzinfo=timezone.utc)
SATURDAY = datetime(2026, 12, 12, 10, 15, tzinfo=timezone.utc)
SUPER = users.Actor.system("superadmin")
STOCK = uuid.UUID(int=30601)    # 915, every site; Admins and Sam may post
BRI_CH = uuid.UUID(int=30602)   # 915, Brighton only; Supervisors may post
WEB = uuid.UUID(int=30603)      # the web app's channel


async def _wipe() -> None:
    async with async_session() as s:
        await s.execute(delete(EventRow).where(EventRow.customer_code == CC))
        for model in (AuditEvent, TeamsTask, NotificationGroup, CustomerNotificationChannel, TenantCompany):
            await s.execute(delete(model).where(model.customer_code == CC))
        await s.execute(delete(Customer).where(Customer.customer_code == CC))
        await s.commit()


@pytest.fixture(autouse=True)
async def _space():
    """Company 915 at Brighton and London; Amin (Admin, every site), Sam (Supervisor, Brighton);
    both roles may post to Teams; #stock, #bri and the web app's channel."""
    await _wipe()
    async with async_session() as s:
        s.add(Customer(customer_code=CC, display_name="C306c", timezone="UTC", notifications_enabled=True))
        s.add_all([TenantSite(customer_code=CC, site_id="BRI", name="Brighton", sort_order=1),
                   TenantSite(customer_code=CC, site_id="LON", name="London", sort_order=2)])
        s.add(TenantCompany(customer_code=CC, company="915", state=ENABLED, first_seen_at=MONDAY, last_seen_at=MONDAY))
        s.add_all([
            CustomerNotificationChannel(id=STOCK, customer_code=CC, channel_type="teams", name="stock", config={},
                                        company="915", all_sites=True, gets_web_alerts=False),
            CustomerNotificationChannel(id=BRI_CH, customer_code=CC, channel_type="teams", name="bri", config={},
                                        company="915", gets_web_alerts=False),
            CustomerNotificationChannel(id=WEB, customer_code=CC, channel_type="teams", name="support", config={})])
        await s.flush()
        s.add(NotificationChannelSite(channel_id=BRI_CH, site_id="BRI"))
        s.add_all([NotificationChannelPoster(channel_id=STOCK, kind="role", value="admin"),
                   NotificationChannelPoster(channel_id=STOCK, kind="person", value="u-sam"),
                   NotificationChannelPoster(channel_id=BRI_CH, kind="role", value="supervisor")])
        await s.commit()
        for oid, name, role, sites in (("u-amin", "Amin Talukder", "admin", ()),
                                       ("u-sam", "Sam Super", "supervisor", ("BRI",))):
            await users.create_user(s, CC, oid, actor=SUPER, now=MONDAY, change=users.UserChange(
                display_name=name, role_code=role, site_ids=sites or None, all_sites=not sites))
        for role in ("admin", "supervisor"):
            await records.set_matrix_cell(s, CC, role, "post_to_teams_channels", "allowed", actor=SUPER)
        await s.commit()
    yield
    await _wipe()


def _job(sender: str, kind: str, payload: dict) -> QuestionJob:
    return QuestionJob(job_id=f"j-{uuid.uuid4()}", tenant_id="t", customer_code=CC, conversation_id="c",
                       sender_object_id=sender, sender_name=sender, question=f"triggers: {kind}", source="tab",
                       site_id="BRI", command=Command(kind=kind, by=sender, payload=payload))


async def _make(sender: str, **payload) -> str:
    await trigger_commands.run(_job(sender, "trigger_set", payload), mirror=InMemoryMirrorWriter(), now=MONDAY)
    async with async_session() as db:
        return str(await db.scalar(select(TeamsTrigger.id).where(TeamsTrigger.owner_object_id == sender)
                                   .order_by(TeamsTrigger.created_at.desc()).limit(1)))


async def _issue(kind="count_gap", severity="high", site="BRI", company="915", title="Fig 24 short at H02B",
                 agent="stock") -> uuid.UUID:
    async with async_session() as db:
        row = Advisory(customer_code=CC, site_id=site, agent=agent, severity=severity, title=title, kind=kind,
                       company=company, dedup_key=f"d-{uuid.uuid4()}", source={}, actions=[],
                       opened_at=MONDAY - timedelta(minutes=1))
        db.add(row)
        await db.commit()
        return row.id


async def _tick(now=MONDAY) -> None:
    async with async_session() as db:
        await advisory_runner.notify(db, CC, now=now, enqueue=dispatcher.enqueue, tz=UTC)
        await db.commit()


async def _cards(channel: uuid.UUID) -> list[str]:
    async with async_session() as db:
        return sorted((await db.execute(select(EventRow.dedup_key).join(
            NotificationDelivery, NotificationDelivery.event_id == EventRow.id).where(
            EventRow.customer_code == CC, NotificationDelivery.channel_id == channel))).scalars())


async def _bells(kind: str) -> list[TeamsNotification]:
    async with async_session() as db:
        return list((await db.execute(select(TeamsNotification).where(
            TeamsNotification.customer_code == CC, TeamsNotification.kind == kind))).scalars())


async def _firings() -> list[TeamsTriggerFiring]:
    async with async_session() as db:
        return list((await db.execute(select(TeamsTriggerFiring).where(
            TeamsTriggerFiring.customer_code == CC).order_by(TeamsTriggerFiring.fired_at))).scalars())


# ==================================================== 1. making a trigger


async def test_a_trigger_is_for_one_of_the_four_issue_checks_with_high_only_by_default():
    trigger_id = await _make("u-amin", check_id="counts_match", channel_id=str(STOCK))
    async with async_session() as db:
        row = await db.get(TeamsTrigger, uuid.UUID(trigger_id))
    assert (row.min_severity, row.days, row.all_sites, row.notify_me, row.company) == ("high", "any", True, True, "915")
    for bad in ({"check_id": "data_arriving"}, {"check_id": "counts_match", "min_severity": "low"},
                {"check_id": "counts_match", "days": "shift"},
                {"check_id": "counts_match", "notify_me": False}):
        with pytest.raises(Refused):
            await _make("u-amin", **bad)


async def test_a_trigger_stays_inside_its_makers_sites_and_channels_open_to_them():
    with pytest.raises(Refused, match="London"):
        await _make("u-sam", check_id="counts_match", site_ids=["LON"])
    with pytest.raises(Refused, match="every site"):
        await _make("u-sam", check_id="counts_match", all_sites=True)
    # #bri covers Brighton and is open to Supervisors; the web app's channel is open to nobody
    await _make("u-sam", check_id="counts_match", channel_id=str(BRI_CH))
    with pytest.raises(Refused, match="no longer allowed to post"):
        await _make("u-sam", check_id="counts_match", channel_id=str(WEB))


async def test_nobody_changes_another_persons_trigger_and_triggers_are_refused_in_test():
    trigger_id = await _make("u-amin", check_id="counts_match")
    with pytest.raises(Refused, match="someone else"):
        await trigger_commands.run(_job("u-sam", "trigger_switch", {"trigger_id": trigger_id, "enabled": False}),
                                   mirror=InMemoryMirrorWriter(), now=MONDAY)
    assert all(is_data_action(k) for k in trigger_commands.KINDS)


# ==================================================== 2. firing


async def test_a_new_high_issue_tells_the_owner_and_posts_one_card_with_its_scope_and_owner():
    await _make("u-amin", check_id="counts_match", channel_id=str(STOCK))
    issue = await _issue()
    await _tick()
    assert await _cards(STOCK) == [f"trigger-post:{STOCK}:{issue}"]
    (bell_row,) = await _bells(firing.FIRED)
    assert bell_row.object_id == "u-amin" and "Fig 24 short" in bell_row.title
    async with async_session() as db:
        event = await db.scalar(select(EventRow).where(EventRow.dedup_key == f"trigger-post:{STOCK}:{issue}"))
    facts = event.payload["facts"]
    assert facts["Scope"] == "Company 915 · Brighton" and facts["Rule owner"] == "Amin Talukder"


async def test_high_only_ignores_a_medium_issue_and_medium_or_higher_takes_it_low_never():
    await _make("u-amin", check_id="counts_match", notify_me=True)
    await _make("u-sam", check_id="short_again", min_severity="medium")
    await _issue(severity="medium")
    await _issue(kind="chronic_short", severity="medium", title="Ginger short again")
    await _issue(kind="chronic_short", severity="low", title="Basil short again")
    await _tick()
    titles = sorted(b.title for b in await _bells(firing.FIRED))
    assert titles == ["No item is short again and again: Ginger short again"]


async def test_weekdays_only_does_not_fire_on_saturday():
    await _make("u-amin", check_id="counts_match", days="weekdays")
    async with async_session() as db:
        row = Advisory(customer_code=CC, site_id="BRI", agent="stock", severity="high", title="x", kind="count_gap",
                       company="915", dedup_key="d-sat", source={}, actions=[], opened_at=SATURDAY)
        db.add(row)
        await db.commit()
    await _tick(SATURDAY)
    assert await _bells(firing.FIRED) == []


# ==================================================== 3. company and site isolation


async def test_another_site_or_another_company_never_fires_a_trigger():
    await _make("u-sam", check_id="counts_match", channel_id=str(BRI_CH))
    await _issue(site="LON")
    await _issue(company="920")
    await _tick()
    assert await _bells(firing.FIRED) == [] and await _cards(BRI_CH) == []


async def test_a_channel_never_gets_a_site_it_does_not_cover():
    await _make("u-amin", check_id="counts_match", site_ids=["BRI", "LON"], channel_id=str(STOCK))
    async with async_session() as db:   # #stock narrowed to Brighton after the trigger was made
        channel = await db.get(CustomerNotificationChannel, STOCK)
        channel.all_sites = False
        db.add(NotificationChannelSite(channel_id=STOCK, site_id="BRI"))
        await db.commit()
    await _issue(site="LON", title="Mint 3 short at L01")
    await _tick()
    assert await _cards(STOCK) == []
    (notice,) = await _bells(firing.NOT_POSTED)
    assert "Mint" not in notice.text and "London" not in notice.text and "settings or scope" in notice.text


# ==================================================== 4. revoked permissions


@pytest.mark.parametrize("revoke", ["capability", "poster_list", "deactivated"])
async def test_a_revoked_right_skips_the_post_and_tells_the_owner_without_the_result(revoke):
    await _make("u-sam", check_id="counts_match", channel_id=str(BRI_CH))
    async with async_session() as db:
        if revoke == "capability":
            await records.set_matrix_cell(db, CC, "supervisor", "post_to_teams_channels", "no", actor=SUPER)
        elif revoke == "poster_list":
            await db.execute(delete(NotificationChannelPoster).where(NotificationChannelPoster.channel_id == BRI_CH))
        else:
            await users.update_user(db, CC, "u-sam", actor=SUPER, now=MONDAY,
                                    change=users.UserChange(status="deactivated"), send_welcome=False)
        await db.commit()
    await _issue()
    await _tick()
    assert await _cards(BRI_CH) == []
    (row,) = await _firings()
    assert row.post == "skipped" and row.reason
    notices = await _bells(firing.NOT_POSTED)
    assert all("Fig" not in n.text and "H02B" not in n.text for n in notices)


# ==================================================== 5. duplicates


async def test_a_second_tick_tells_nobody_again():
    await _make("u-amin", check_id="counts_match", channel_id=str(STOCK))
    issue = await _issue()
    await _tick()
    async with async_session() as db:   # as if the stamp were lost: the issue comes round again
        row = await db.get(Advisory, issue)
        row.notified_at = None
        await db.commit()
    await _tick()
    assert len(await _cards(STOCK)) == 1 and len(await _bells(firing.FIRED)) == 1 and len(await _firings()) == 1


async def test_a_channel_a_group_already_posted_to_gets_no_second_card():
    async with async_session() as db:
        group = NotificationGroup(customer_code=CC, name="StockController", topics=["advisory:stock"],
                                  min_severity="high", all_sites=True, company="915", created_by="u-amin")
        db.add(group)
        await db.flush()
        db.add(NotificationGroupChannel(group_id=group.id, channel_id=STOCK))
        await db.commit()
    await _make("u-amin", check_id="counts_match", channel_id=str(STOCK), notify_me=False)
    issue = await _issue()
    await _tick()
    assert await _cards(STOCK) == [f"advisory:{issue}"]
    (row,) = await _firings()
    assert row.post == "already_posted"


async def test_two_triggers_of_one_owner_ring_once_for_one_issue():
    await _make("u-amin", check_id="counts_match", min_severity="high")
    await _make("u-amin", check_id="counts_match", min_severity="medium")
    await _issue()
    await _tick()
    assert len(await _bells(firing.FIRED)) == 1 and len(await _firings()) == 2


# ==================================================== 6. one cap for an owner's triggers on a channel


async def test_two_triggers_on_one_channel_share_five_cards_an_hour_then_one_notice_and_one_summary():
    await _make("u-amin", check_id="counts_match", channel_id=str(STOCK), notify_me=False)
    await _make("u-amin", check_id="short_again", min_severity="medium", channel_id=str(STOCK), notify_me=False)
    for i in range(4):
        await _issue(title=f"gap {i}")
    for i in range(3):
        await _issue(kind="chronic_short", severity="medium", title=f"short {i}")
    await _tick()
    posts = sorted(f.post for f in await _firings())
    assert posts == ["held", "held"] + ["sent"] * 5
    cards = await _cards(STOCK)
    assert sum(k.startswith("trigger-post:") for k in cards) == 5
    assert sum(k.startswith("trigger-cap:") for k in cards) == 1
    async with async_session() as db:
        assert await firing.summaries_due(db, CC, now=MONDAY + timedelta(hours=1), tz=UTC,
                                          enqueue=dispatcher.enqueue) == 1
        assert await firing.summaries_due(db, CC, now=MONDAY + timedelta(hours=1), tz=UTC,
                                          enqueue=dispatcher.enqueue) == 1  # queued again: outbox drops it
    assert sum(k.startswith("trigger-summary:") for k in await _cards(STOCK)) == 1


# ==================================================== 7. routines choose a channel


async def _routine(sender: str, **payload):
    from app.services.tasks import commands as task_commands
    job = QuestionJob(job_id=f"j-{uuid.uuid4()}", tenant_id="t", customer_code=CC, conversation_id="c",
                      sender_object_id=sender, sender_name=sender, question="task", source="tab", site_id="BRI",
                      command=Command(kind="task_create", by=sender, payload={
                          "kind": "schedule", "title": "Short picks", "query_text": "short picks today",
                          "when": {"kind": "recurring", "time": "07:30", "weekdays": [0, 1, 2, 3, 4]}, **payload}))
    return await task_commands.run(job, mirror=InMemoryMirrorWriter())


async def test_a_scheduled_report_may_choose_only_a_channel_open_to_its_owner():
    await _routine("u-sam", target_channel_id=str(BRI_CH))
    with pytest.raises(Refused, match="cannot post there"):
        await _routine("u-sam", target_channel_id=str(WEB))
    async with async_session() as db:
        task = await db.scalar(select(TeamsTask).where(TeamsTask.customer_code == CC))
    assert task.target_channel_id == BRI_CH


async def test_a_report_posts_its_runs_scope_and_a_channel_problem_keeps_the_result_in_results():
    from app.services.tasks import runner as task_runner
    await _routine("u-sam", target_channel_id=str(BRI_CH))
    async with async_session() as db:
        task = await db.scalar(select(TeamsTask).where(TeamsTask.customer_code == CC))
        run = TeamsTaskRun(task_id=task.id, customer_code=CC, planned_at=MONDAY, started_at=MONDAY, trigger="time",
                           company="915", site_ids=["BRI"], outcome="sent", text="12 short picks")
        db.add(run)
        await db.flush()
        await task_runner._post_to_channel(db, task, run, "12 short picks", [], now=MONDAY, enqueue=dispatcher.enqueue)
        await db.commit()
    assert len(await _cards(BRI_CH)) == 1
    async with async_session() as db:   # Sam is taken off #bri's list: the next run keeps its result
        await db.execute(delete(NotificationChannelPoster).where(NotificationChannelPoster.channel_id == BRI_CH))
        task = await db.scalar(select(TeamsTask).where(TeamsTask.customer_code == CC))
        run = TeamsTaskRun(task_id=task.id, customer_code=CC, planned_at=MONDAY + timedelta(days=1),
                           started_at=MONDAY, trigger="time", company="915", site_ids=["BRI"], outcome="sent",
                           text="9 short picks")
        db.add(run)
        await db.flush()
        await task_runner._post_to_channel(db, task, run, "9 short picks", [], now=MONDAY, enqueue=dispatcher.enqueue)
        await db.commit()
        kept = run.text
    assert len(await _cards(BRI_CH)) == 1 and kept == "9 short picks"
    notices = [n for n in await _bells("routine_not_delivered") if n.subject_id.startswith("post:")]
    assert len(notices) == 1 and "9 short" not in notices[0].text and "Results" in notices[0].text


async def test_a_run_frozen_to_brighton_is_not_posted_after_its_owner_loses_brighton():
    from app.services.tasks import runner as task_runner
    await _routine("u-sam", target_channel_id=str(BRI_CH))
    async with async_session() as db:
        task = await db.scalar(select(TeamsTask).where(TeamsTask.customer_code == CC))
        run = TeamsTaskRun(task_id=task.id, customer_code=CC, planned_at=MONDAY, started_at=MONDAY, trigger="time",
                           company="915", site_ids=["BRI"], outcome="sent", text="12 short picks")
        db.add(run)
        await db.flush()
        await users.update_user(db, CC, "u-sam", actor=SUPER, now=MONDAY,
                                change=users.UserChange(site_ids=("LON",), all_sites=False), send_welcome=False)
        await task_runner._post_to_channel(db, task, run, "12 short picks", [], now=MONDAY, enqueue=dispatcher.enqueue)
        await db.commit()
        assert run.outcome == "skipped"
    assert await _cards(BRI_CH) == []


# ==================================================== 8. web alerts under trigger load


async def test_under_trigger_load_web_errors_reach_exactly_the_web_channels_and_go_first(monkeypatch):
    async with async_session() as db:   # #stock gets web alerts too, so both kinds share its budget
        (await db.get(CustomerNotificationChannel, STOCK)).gets_web_alerts = True
        await db.commit()
    for i in range(30):
        await dispatcher.enqueue(dispatcher.NotificationEvent(
            event_type="trigger", customer_code=CC, title=f"t{i}", dedup_key=f"load:{uuid.uuid4()}",
            target_channel_ids=[str(STOCK)]))
    for i in range(3):
        await dispatcher.enqueue(dispatcher.NotificationEvent(
            event_type="transaction_error", customer_code=CC, title=f"e{i}", dedup_key=f"err:{uuid.uuid4()}"))
    async with async_session() as db:
        web_targets = sorted({c for (c,) in (await db.execute(select(NotificationDelivery.channel_id).join(
            EventRow, EventRow.id == NotificationDelivery.event_id).where(
            EventRow.customer_code == CC, EventRow.event_type == "transaction_error"))).all()}, key=str)
    assert web_targets == sorted([STOCK, WEB], key=str)
    attempted: list = []

    async def _record(did):
        attempted.append(did)
    monkeypatch.setattr(dispatcher, "_attempt_delivery", _record)
    monkeypatch.setattr(dispatcher.settings, "notification_channel_max_per_minute", 20)
    await dispatcher.deliver_due(batch=500)
    async with async_session() as db:
        kinds = (await db.execute(select(EventRow.event_type, NotificationDelivery.channel_id).join(
            NotificationDelivery, NotificationDelivery.event_id == EventRow.id).where(
            NotificationDelivery.id.in_(attempted)))).all()
    on_stock = [k for k, ch in kinds if ch == STOCK]
    assert on_stock.count("transaction_error") == 3          # every web error on the shared channel went
    assert on_stock.count("trigger") == 10                   # trigger cards kept to half the budget


# ==================================================== 9. the person's row


async def test_the_row_lists_only_channels_the_person_may_post_to_and_what_fired_today():
    await _make("u-sam", check_id="counts_match", channel_id=str(BRI_CH))
    await _issue()
    await _tick()
    async with async_session() as db:
        payload = await triggers_mirror.person_payload(db, CC, "u-sam", now=MONDAY + timedelta(minutes=5))
    assert [c["name"] for c in payload["channels"]] == ["bri", "stock"]
    assert payload["channels"][0]["scope_label"] == "Company 915 · Brighton"
    (trigger,) = payload["triggers"]
    assert trigger["fired_today"] == 1 and trigger["channel"]["name"] == "bri" and payload["can_post"] is True
    assert [c["id"] for c in payload["checks"]] == ["counts_match", "locations_have_stock", "short_again",
                                                    "leave_complete"]
    async with async_session() as db:
        nobody = await triggers_mirror.person_payload(db, CC, "u-nobody", now=MONDAY)
    assert nobody["channels"] == [] and nobody["can_post"] is False


# ==================================================== 10. the routine dialog picks a channel (chunk 306d)


async def _routine_form(sender: str, values: dict, *, kind="task_create", task_id=None):
    from app.services.tasks import commands as task_commands
    payload = ({"form_id": "new_schedule", "values": values} if kind == "task_create"
               else {"task_id": task_id, "action": "edit", "fields": {"form_id": "new_schedule", "values": values}})
    job = QuestionJob(job_id=f"j-{uuid.uuid4()}", tenant_id="t", customer_code=CC, conversation_id="c",
                      sender_object_id=sender, sender_name=sender, question="task", source="tab", site_id="BRI",
                      command=Command(kind=kind, by=sender, payload=payload))
    return await task_commands.run(job, mirror=InMemoryMirrorWriter())


FORM = {"what": "short picks today", "how_often": "Every weekday", "time": "07:30", "send_to": "Me, in the app",
        "show_as": "A table"}


async def test_the_routine_dialog_saves_the_channel_it_picked_and_refuses_one_not_open_to_its_owner():
    await _routine_form("u-sam", {**FORM, "post_channel_id": str(BRI_CH)})
    async with async_session() as db:
        task = await db.scalar(select(TeamsTask).where(TeamsTask.customer_code == CC))
    assert (task.target_channel_id, task.target, task.target_group_id) == (BRI_CH, "me", None)
    with pytest.raises(Refused, match="cannot post there"):
        await _routine_form("u-sam", {**FORM, "post_channel_id": str(WEB)})


async def test_editing_in_the_dialog_changes_or_clears_the_channel_and_a_blank_one_means_off():
    await _routine_form("u-amin", {**FORM, "post_channel_id": str(STOCK)})
    async with async_session() as db:
        task = await db.scalar(select(TeamsTask).where(TeamsTask.customer_code == CC))
    await _routine_form("u-amin", {**FORM, "post_channel_id": ""}, kind="task_update", task_id=str(task.id))
    async with async_session() as db:
        assert (await db.get(TeamsTask, task.id)).target_channel_id is None
    # a form that does not carry the field leaves the channel as it is
    await _routine_form("u-amin", {**FORM, "post_channel_id": str(STOCK)}, kind="task_update", task_id=str(task.id))
    await _routine_form("u-amin", FORM, kind="task_update", task_id=str(task.id))
    async with async_session() as db:
        assert (await db.get(TeamsTask, task.id)).target_channel_id == STOCK
    # and a channel the owner is not on the list of is refused on edit too (Amin is not on #bri's)
    with pytest.raises(Refused, match="no longer allowed to post to bri"):
        await _routine_form("u-amin", {**FORM, "post_channel_id": str(BRI_CH)}, kind="task_update", task_id=str(task.id))
