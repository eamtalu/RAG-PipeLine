"""Chunk 298 (routines and watches by company, site and user, step 3): nothing is delivered on a
permission that has changed since the result was made.

A result was checked when its run started and then delivered whenever its turn came: at once
under the Teams bell, up to twelve hours later after the owner's quiet hours, or to a channel
after its retries. From this chunk every delivery is checked again against the scope the run
read: the owner must still have that company and those sites, and a channel's group must still
be switched on and cover them. When either fails the output is discarded, nothing of it is sent,
and the owner is told with the scope's label and the reason. Opening a result is checked the
same way. Made-up company numbers on purpose.

Pinned here
-----------
    owner     still has the run's scope -> deliver ; lost a site, lost access, or another
              company is in use -> not delivered
    channel   the group covers the run's company and every site -> post ; narrowed, switched
              off, gone, or of another company -> not posted
    discard   the run keeps no figures, says why, and the owner gets one notice with the label
              and no data ; the bell row that held the answer's first line is closed
    bell      a delivery carries the label and names its result ; a delivery whose owner lost
              the scope while it waited becomes the notice instead
    opening   a result whose scope the owner no longer has is listed without its figures
    saving    a routine cannot be saved for a group that does not cover its scope
    groups    a new group takes the company in use
    in-app    the person's bell list holds their routine results and watch changes, labelled,
              each opening its own result
"""
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select, update

from app.persistence.models.customer import Customer
from app.persistence.models.notification_group import NotificationGroup, NotificationGroupSite
from app.persistence.models.task import TeamsTask, TeamsTaskRun
from app.persistence.models.teams_notification import TeamsNotification
from app.persistence.models.tenant_company import ENABLED, NOT_CONFIGURED, TenantCompany
from app.persistence.models.watch import Watch, WatchEvent
from app.persistence.repositories.site_repository import SiteRepository
from app.services.access import AccessRecord
from app.services.groups import store as groups_store
from app.services.groups.store import GroupSites
from app.services.tasks import delivery, inbox_items, store
from app.services.tasks import mirror as tasks_mirror
from app.services.teams import bell
from tests.company_fixtures import enabled_company

CC = "test_c298"
TZ = ZoneInfo("Europe/London")
NOW = datetime(2026, 10, 2, 8, 0, tzinfo=timezone.utc)
ONCE = {"kind": "once", "at": (NOW + timedelta(hours=1)).isoformat()}
CAPS = {"ask": "allowed", "view_own_site": "allowed", "view_all_sites": "allowed"}
ANSWER = "42 lines are short in Alpha and Beta"


def _person(*sites: str, status: str = "active") -> AccessRecord:
    return AccessRecord(CC, "u-1", "Sam Lee", "supervisor", "Supervisor", status, False, tuple(sites), CAPS)


@pytest.fixture
async def space(db, monkeypatch):
    db.add(Customer(customer_code=CC, name="delivery probe", timezone="Europe/London"))
    await db.flush()
    db.add(enabled_company(CC, "701"))
    for order, (site, name) in enumerate((("AAA", "Alpha"), ("BBB", "Beta"), ("CCC", "Gamma"))):
        await SiteRepository(db).upsert(CC, site, name, sort_order=order)
    await db.flush()
    db.info["owner"] = _person("AAA", "BBB")

    async def record_now(session, customer_code, object_id):
        return db.info["owner"]

    monkeypatch.setattr(delivery.access, "access_record_for", record_now)
    return db


async def _run(db, *, sites=("AAA", "BBB"), group_id=None) -> tuple[TeamsTask, TeamsTaskRun]:
    task = await store.create(db, CC, owner_object_id="u-1", owner_name="Sam Lee", kind="schedule",
                              title="Short products", when=dict(ONCE), tz=TZ, now=NOW, query_text="q",
                              company="701", site_ids=list(sites), target="channel" if group_id else "me",
                              target_group_id=group_id)
    run = TeamsTaskRun(task_id=task.id, customer_code=CC, planned_at=NOW, started_at=NOW, finished_at=NOW,
                       outcome="sent", text=ANSWER, blocks=[{"type": "kpis", "tiles": []}], company="701",
                       site_ids=list(sites))
    db.add(run)
    await db.flush()
    return task, run


async def _group(db, name: str, *, company: str | None = "701", sites=("AAA", "BBB"), enabled=True) -> NotificationGroup:
    group = NotificationGroup(customer_code=CC, name=name, topics=[], company=company, enabled=enabled,
                              all_sites=sites is None)
    db.add(group)
    await db.flush()
    db.add_all([NotificationGroupSite(group_id=group.id, site_id=s) for s in (sites or ())])
    await db.flush()
    return group


async def _enable(db, company: str) -> None:
    await db.execute(update(TenantCompany).where(TenantCompany.customer_code == CC).values(state=NOT_CONFIGURED))
    row = await db.scalar(select(TenantCompany).where(TenantCompany.customer_code == CC,
                                                      TenantCompany.company == company))
    if row is None:
        db.add(enabled_company(CC, company))
    else:
        row.state = ENABLED
    await db.flush()


# ==================================================== 1. the owner


async def test_a_result_is_delivered_while_its_owner_still_has_the_runs_scope(space):
    task, run = await _run(space)
    assert await delivery.check_owner(space, run, task) is None
    space.info["owner"] = _person("AAA", "BBB", "CCC")  # more sites change nothing
    assert await delivery.check_owner(space, run, task) is None


async def test_a_result_is_not_delivered_once_its_owner_lost_part_of_the_scope(space):
    task, run = await _run(space)
    space.info["owner"] = _person("AAA")
    assert await delivery.check_owner(space, run, task) == "your access to Beta changed"
    space.info["owner"] = _person("AAA", "BBB", status="disabled")
    assert await delivery.check_owner(space, run, task) == "you no longer have access"
    space.info["owner"] = _person("AAA", "BBB")
    await _enable(space, "702")
    assert await delivery.check_owner(space, run, task) == "company 701 is not the company in use now"


# ==================================================== 2. the channel


async def test_a_post_needs_a_group_that_covers_the_runs_company_and_every_site(space):
    covering = await _group(space, "Both")
    every = await _group(space, "Every site", sites=None)
    task, run = await _run(space, group_id=covering.id)
    assert await delivery.check_post(space, run, task) is None
    task.target_group_id = every.id
    assert await delivery.check_post(space, run, task) is None


@pytest.mark.parametrize("group, reason", [
    (dict(name="Alpha only", sites=("AAA",)), "the group Alpha only does not cover Beta"),
    (dict(name="Off", enabled=False), "its group is switched off or gone"),
    (dict(name="Other company", company="702"), "the group Other company is for company 702, not 701"),
    (dict(name="No company", company=None), "the group No company has no company set"),
])
async def test_a_post_is_refused_when_the_group_does_not_cover_the_run(space, group, reason):
    made = await _group(space, **group)
    task, run = await _run(space, group_id=made.id)
    assert await delivery.check_post(space, run, task) == reason


async def test_a_post_is_refused_when_the_owner_lost_the_scope_even_if_the_group_covers_it(space):
    covering = await _group(space, "Both")
    task, run = await _run(space, group_id=covering.id)
    space.info["owner"] = _person("AAA")
    assert await delivery.check_post(space, run, task) == "your access to Beta changed"


# ==================================================== 3. discarding


async def test_a_discarded_result_keeps_no_figures_and_its_owner_gets_one_notice_without_data(space):
    task, run = await _run(space)
    await bell.queue(space, CC, object_id="u-1", kind="routine_ran", subject_id=str(run.id), title=task.title,
                     text=ANSWER, tab="routines", now=NOW)
    await delivery.discard(space, run, task, "your access to Beta changed", now=NOW)
    await delivery.discard(space, run, task, "your access to Beta changed", now=NOW)  # a retry changes nothing
    assert (run.outcome, run.blocks) == ("skipped", None)
    assert run.text == "not delivered: your access to Beta changed"
    rows = {r.kind: r for r in (await space.execute(select(TeamsNotification).where(
        TeamsNotification.customer_code == CC))).scalars()}
    assert set(rows) == {"routine_ran", "routine_not_delivered"}
    assert rows["routine_ran"].status == "skipped" and ANSWER not in rows["routine_ran"].text
    notice = rows["routine_not_delivered"]
    assert notice.title == "Short products"
    assert notice.text == "Company 701 · Alpha, Beta · not delivered: your access to Beta changed"
    assert "42" not in notice.text


# ==================================================== 4. the Teams bell


class _Poster:
    def __init__(self):
        self.sent: list[dict] = []

    async def post(self, payload: dict) -> bell.Handed:
        self.sent.append(payload)
        return bell.Handed("sent")


async def _queued(db, run, task) -> TeamsNotification:
    await bell.queue(db, CC, object_id="u-1", kind="routine_ran", subject_id=str(run.id), title=task.title,
                     text=ANSWER, tab="routines", now=NOW)
    row = await db.scalar(select(TeamsNotification).where(TeamsNotification.subject_id == str(run.id)))
    row.status = "queued"
    await db.flush()
    return row


async def test_a_bell_delivery_carries_the_label_and_names_its_result(space):
    task, run = await _run(space, sites=("BBB",))
    row = await _queued(space, run, task)
    payload = await delivery.for_bell(space, row, now=NOW)
    assert payload["text"] == f"Company 701 · Beta · {ANSWER}"
    assert (payload["scope_label"], payload["subject_id"], payload["kind"]) == ("Company 701 · Beta", str(run.id), "routine_ran")


async def test_a_bell_delivery_whose_owner_lost_the_scope_becomes_the_notice(space):
    task, run = await _run(space)
    row = await _queued(space, run, task)
    space.info["owner"] = _person("AAA")  # revoked while the notification waited
    payload = await delivery.for_bell(space, row, now=NOW)
    assert payload["kind"] == "routine_not_delivered"
    assert payload["text"] == "Company 701 · Alpha, Beta · not delivered: your access to Beta changed"
    assert ANSWER not in str(payload) and run.blocks is None and row.kind == "routine_not_delivered"


async def test_an_unscoped_bell_delivery_has_no_label(space):
    await bell.queue(space, CC, object_id="u-1", kind="user_welcome", subject_id="w-1", title="welcome",
                     text="You were given access", tab="home", now=NOW)
    row = await space.scalar(select(TeamsNotification).where(TeamsNotification.subject_id == "w-1"))
    payload = await delivery.for_bell(space, row, now=NOW)
    assert payload["text"] == "You were given access" and payload["scope_label"] is None


async def test_a_watch_alert_carries_its_watchs_label(space):
    watch = Watch(customer_code=CC, owner_object_id="u-1", company="701", site_id="BBB", kind="delivery",
                  entity_id="D-1", label="D-1", status="active", created_at=NOW, updated_at=NOW)
    space.add(watch)
    await space.flush()
    event = WatchEvent(customer_code=CC, watch_id=watch.id, owner_object_id="u-1", seq=1, at=NOW,
                       new_status="at_risk", is_alert=True, summary="D-1 is at risk")
    space.add(event)
    await space.flush()
    await bell.queue(space, CC, object_id="u-1", kind="watch_alert", subject_id=str(event.id), title="D-1",
                     text="D-1 is at risk", tab="watchlist", now=NOW)
    row = await space.scalar(select(TeamsNotification).where(TeamsNotification.subject_id == str(event.id)))
    payload = await delivery.for_bell(space, row, now=NOW)
    assert payload["text"] == "Company 701 · Beta · D-1 is at risk"
    # the owner lost Beta while it waited: nothing about the delivery is sent
    space.info["owner"] = _person("AAA")
    assert await delivery.for_bell(space, row, now=NOW) is None


# ==================================================== 5. opening a result


async def test_a_result_whose_scope_the_owner_lost_is_listed_without_its_figures(space, monkeypatch):
    task, run = await _run(space)

    async def record_now(session, customer_code, object_id):
        return space.info["owner"]

    monkeypatch.setattr(tasks_mirror.access, "access_record_for", record_now)
    shown = (await tasks_mirror.runs_payload(space, CC, "u-1", now=NOW))["runs"][0]
    assert shown["text"] == ANSWER and shown["withheld_reason"] is None
    space.info["owner"] = _person("AAA")
    hidden = (await tasks_mirror.runs_payload(space, CC, "u-1", now=NOW))["runs"][0]
    assert (hidden["text"], hidden["has_blocks"], hidden.get("blocks")) == ("", False, None)
    assert hidden["withheld_reason"] == "You no longer have access to Company 701 · Alpha, Beta, so this result is not shown."
    assert hidden["scope_label"] == "Company 701 · Alpha, Beta"


# ==================================================== 6. saving and groups


async def test_a_routine_cannot_be_saved_for_a_group_that_does_not_cover_its_scope(space):
    narrow = await _group(space, "Alpha only", sites=("AAA",))
    wide = await _group(space, "Both")
    assert await delivery.check_destination(space, CC, company="701", site_ids=["AAA", "BBB"],
                                            group_id=narrow.id) == "the group Alpha only does not cover Beta"
    assert await delivery.check_destination(space, CC, company="701", site_ids=["AAA"], group_id=narrow.id) is None
    assert await delivery.check_destination(space, CC, company="701", site_ids=["AAA", "BBB"], group_id=wide.id) is None


async def test_in_a_space_with_no_company_a_group_is_checked_by_its_sites_alone(space):
    plain = await _group(space, "Plain", company=None, sites=("AAA",))
    assert await delivery.check_destination(space, CC, company=None, site_ids=["AAA"], group_id=plain.id) is None
    assert await delivery.check_destination(space, CC, company=None, site_ids=["AAA", "BBB"],
                                            group_id=plain.id) == "the group Plain does not cover Beta"


async def test_a_new_group_takes_the_company_in_use(space):
    group = await groups_store.set_group(space, CC, group_id=None, name="Stock", topics=["schedule"], min_severity="high",
                                         channel_ids=[], member_object_ids=[], actor_object_id="u-1", now=NOW,
                                         sites=GroupSites.of(False, ["AAA"]))
    assert group.company == "701"


# ==================================================== 7. the in-app bell


async def test_the_in_app_list_holds_routine_results_and_watch_changes_with_their_labels(space, monkeypatch):
    task, run = await _run(space, sites=("BBB",))
    watch = Watch(customer_code=CC, owner_object_id="u-1", company="701", site_id=None, kind="product",
                  entity_id="I-1", label="Ginger", status="active", created_at=NOW, updated_at=NOW)
    space.add(watch)
    await space.flush()
    space.add(WatchEvent(customer_code=CC, watch_id=watch.id, owner_object_id="u-1", seq=1,
                         at=NOW + timedelta(minutes=5), new_status="counted_empty", is_alert=True,
                         summary="counted empty at B-07-01"))
    await space.flush()
    items = await inbox_items.for_person(space, CC, "u-1", record=space.info["owner"], now=NOW + timedelta(hours=1))
    assert [(i["kind"], i["title"], i["line"], i["opens"]) for i in items] == [
        ("watch_changed", "Ginger: counted empty at B-07-01", "Company 701 · All sites", "watchlist"),
        ("routine_ran", "Short products ran", "Company 701 · Beta", f"routines:run:{run.id}"),
    ]
    # a result the person can no longer open is not announced in the list either
    lost = await inbox_items.for_person(space, CC, "u-1", record=_person("AAA"), now=NOW + timedelta(hours=1))
    assert [i["kind"] for i in lost] == ["watch_changed"]


async def test_a_group_made_before_groups_had_a_company_can_be_approved_for_one(space):
    from app.services.tasks import scope_backfill
    old = await _group(space, "Old", company=None, sites=None)
    kept = await _group(space, "Kept", company="702")
    assert await scope_backfill.fill_groups(space, CC, company="701", dry_run=True) == 1
    assert await scope_backfill.fill_groups(space, CC, company="701") == 1
    assert (old.company, old.all_sites, kept.company) == ("701", True, "702")


# ==================================================== chunk 300: the company is shown, nothing more


async def test_the_groups_row_names_the_company_each_group_is_approved_for(space):
    """Display only: the Admin screen reads the company from the row; what may be posted is
    still decided by check_destination, which this does not touch."""
    from app.services.groups import mirror as groups_mirror
    approved = await _group(space, "Approved", company="701", sites=("AAA",))
    older = await _group(space, "Older", company=None, sites=("AAA",))
    row = await groups_mirror.groups_payload(space, CC, now=NOW)
    shown = {g["name"]: (g["company"], g["scope_label"]) for g in row["groups"]}
    assert shown == {"Approved": ("701", "Company 701 · Alpha"), "Older": (None, None)}
    # the checks before a post are as they were: the older group still receives nothing of 701
    assert await delivery.check_destination(space, CC, company="701", site_ids=["AAA"], group_id=approved.id) is None
    assert "has no company set" in await delivery.check_destination(
        space, CC, company="701", site_ids=["AAA"], group_id=older.id)
