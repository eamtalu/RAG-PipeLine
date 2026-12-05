"""Chunk 297 (routines and watches by company, site and user, step 2): a run records the scope it
read, every scoped message carries one label, and a manual run stays inside the current view.

A run row said when it ran and what it answered, not for which company and sites. So a result
could only be labelled from the dashboard's selection, which may have changed since. From this
chunk the scope a run may read is decided once, when it starts, and written on the run: the
question is asked inside exactly that, and the result is listed and labelled with it, whatever
is selected meanwhile. One function builds the label ("Company 915 · Brighton") from an event's
own scope. Made-up company numbers on purpose.

Pinned here
-----------
    label     one site ; several (three named, the rest counted) ; "All sites" only when the
              event covers every site of the company ; nothing for an unscoped message
    frozen    a scheduled run writes the company and the sites it read, and asks inside them
    view      a manual run reads the saved sites cut down to the view ; All sites never reads
              beyond the saved sites ; a view the routine is not about is refused
    switch    the result keeps the scope it ran with, and its label, after the view changed
    lists     a person's rows hold the routines of the company in use (and the ones saved
              before routines had a company), each with its label
    once      two workers cannot both claim one due routine, and one planned time has one run
"""
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError

from app.config.database import async_session
from app.persistence.models.customer import Customer
from app.persistence.models.task import TeamsTask, TeamsTaskRun
from app.persistence.models.tenant_company import ENABLED, NOT_CONFIGURED, TenantCompany
from app.persistence.repositories.site_repository import SiteRepository
from app.services.access import AccessRecord
from app.services.tasks import mirror as tasks_mirror
from app.services.tasks import runner, store
from app.services.tasks import scope as routine_scope
from app.services.teams import scope_label
from tests.company_fixtures import enabled_company

CC = "test_c297"
TZ = ZoneInfo("Europe/London")
NOW = datetime(2026, 10, 2, 8, 0, tzinfo=timezone.utc)
ONCE = {"kind": "once", "at": (NOW + timedelta(hours=1)).isoformat()}
CAPS = {"ask": "allowed", "view_own_site": "allowed", "view_all_sites": "allowed"}
SITES = {"AAA": "Alpha", "BBB": "Beta", "CCC": "Gamma", "DDD": "Delta", "EEE": "Epsilon"}


def _person(*sites: str, all_sites: bool = False) -> AccessRecord:
    return AccessRecord(CC, "u-1", "Sam Lee", "supervisor", "Supervisor", "active", all_sites, tuple(sites), CAPS)


# ==================================================== 1. the label, no database


def test_the_label_names_the_company_and_the_site():
    assert scope_label.text("915", ["AAA"], names=SITES) == "Company 915 · Alpha"


def test_several_sites_are_named_up_to_three_and_the_rest_counted():
    assert scope_label.text("915", ["BBB", "AAA"], names=SITES) == "Company 915 · Alpha, Beta"
    assert scope_label.text("915", ["AAA", "BBB", "CCC", "DDD"], names=SITES) == "Company 915 · Alpha, Beta, Gamma +1"


def test_all_sites_is_said_only_when_every_site_of_the_company_is_covered():
    assert scope_label.text("915", list(SITES), names=SITES) == "Company 915 · All sites"
    # a watch on an item names no site: it is about the whole company
    assert scope_label.text("915", None, names=SITES) == "Company 915 · All sites"
    # one site of a one-site company is still named, because that is what the reader knows it as
    assert scope_label.text("915", ["AAA"], names={"AAA": "Alpha"}) == "Company 915 · Alpha"


def test_an_unscoped_message_has_no_label():
    assert scope_label.text(None, None, names=SITES) is None
    assert scope_label.text(None, ["AAA"], names=SITES) is None


# ==================================================== 2. on rows


@pytest.fixture
async def space(db):
    db.add(Customer(customer_code=CC, name="run scope probe", timezone="Europe/London"))
    await db.flush()
    db.add(enabled_company(CC, "701"))
    for order, (site, name) in enumerate(list(SITES.items())[:3]):
        await SiteRepository(db).upsert(CC, site, name, sort_order=order)
    await db.flush()
    return db


async def _routine(db, record: AccessRecord, site_id: str | None) -> TeamsTask:
    company, sites = await routine_scope.saved_for(db, record, CC, site_id)
    task = await store.create(db, CC, owner_object_id="u-1", owner_name="Sam Lee", kind="schedule",
                              title="Short products", when=dict(ONCE), tz=TZ, now=NOW,
                              query_text="what is short today?", site_id=site_id, company=company, site_ids=sites)
    task.next_fire_at = NOW
    return task


async def _enable(db, company: str) -> None:
    """Make `company` the one company in use in the test space."""
    await db.execute(update(TenantCompany).where(TenantCompany.customer_code == CC).values(state=NOT_CONFIGURED))
    row = await db.scalar(select(TenantCompany).where(TenantCompany.customer_code == CC,
                                                      TenantCompany.company == company))
    if row is None:
        db.add(enabled_company(CC, company))
    else:
        row.state = ENABLED
    await db.flush()


def _asking(seen: list):
    async def run_query(task, site_ids=None):
        seen.append(site_ids)
        return {"answer": "42 short", "blocks": []}
    return run_query


def _owner_is(monkeypatch, record: AccessRecord) -> None:
    async def record_now(db, customer_code, object_id):
        return record
    monkeypatch.setattr(runner.access, "access_record_for", record_now)


async def test_a_scheduled_run_writes_the_scope_it_read_and_asks_inside_it(space, monkeypatch):
    task = await _routine(space, _person("AAA", "BBB"), None)
    _owner_is(monkeypatch, _person("AAA", "CCC"))  # lost BBB, gained CCC
    seen: list = []
    run = await runner.fire(space, task, now=NOW, tz=TZ, run_query=_asking(seen), enqueue=None,
                            catch_up=timedelta(hours=6))
    assert (run.outcome, run.company, run.site_ids) == ("sent", "701", ["AAA"])
    assert seen == [("AAA",)]


async def test_a_manual_run_reads_the_saved_sites_cut_down_to_the_view(space, monkeypatch):
    task = await _routine(space, _person("AAA", "BBB"), None)
    _owner_is(monkeypatch, _person(all_sites=True))
    seen: list = []
    by_hand = dict(actor_object_id="u-1", actor_name="Sam Lee", now=NOW, run_query=_asking(seen))
    on_site = await runner.run_by_hand(space, task, view_site_id="AAA", **by_hand)
    on_all = await runner.run_by_hand(space, task, view_site_id=None, **{**by_hand, "now": NOW + timedelta(seconds=1)})
    assert (on_site.site_ids, on_all.site_ids) == (["AAA"], ["AAA", "BBB"])  # never CCC, though the owner has it
    assert seen == [("AAA",), ("AAA", "BBB")]
    with pytest.raises(ValueError) as refused:
        await runner.run_by_hand(space, task, view_site_id="CCC", **{**by_hand, "now": NOW + timedelta(seconds=2)})
    assert str(refused.value) == "this routine is not about Gamma; open it from Alpha, Beta or All sites"


async def test_a_result_keeps_the_scope_it_ran_with_whatever_is_selected_afterwards(space, monkeypatch):
    task = await _routine(space, _person("AAA", "BBB"), None)
    _owner_is(monkeypatch, _person("AAA", "BBB"))
    run = await runner.run_by_hand(space, task, view_site_id="AAA", actor_object_id="u-1", actor_name="Sam Lee",
                                   now=NOW, run_query=_asking([]))
    # the person now looks at Beta, and the company in use changes: the result is still Alpha's
    await _enable(space, "702")
    names = await scope_label.site_names(space, CC)
    shown = store.run_payload(run, task, TZ, with_blocks=False, names=names)
    assert (shown["company"], shown["site_ids"], shown["scope_label"]) == ("701", ["AAA"], "Company 701 · Alpha")


async def test_a_persons_rows_hold_the_routines_of_the_company_in_use_with_their_labels(space):
    mine = await _routine(space, _person("AAA"), "AAA")
    old = await store.create(space, CC, owner_object_id="u-1", owner_name="Sam Lee", kind="schedule",
                             title="Saved before", when=dict(ONCE), tz=TZ, now=NOW, query_text="q")
    await _enable(space, "702")
    other = await _routine(space, _person("AAA"), "AAA")
    other.title = "Of 702"
    await space.flush()
    row = await tasks_mirror.user_payload(space, CC, "u-1", now=NOW)
    assert sorted((s["title"], s["scope_label"]) for s in row["schedules"]) == [
        ("Of 702", "Company 702 · Alpha"), ("Saved before", None)]
    await _enable(space, "701")
    row = await tasks_mirror.user_payload(space, CC, "u-1", now=NOW)
    assert sorted(s["title"] for s in row["schedules"]) == ["Saved before", "Short products"]
    assert {mine.id, old.id, other.id} == {t.id for t in await store.list_for_owner(space, CC, "u-1")}


# ==================================================== 3. once only


async def _wipe() -> None:
    from sqlalchemy import delete
    async with async_session() as db:
        await db.execute(delete(Customer).where(Customer.customer_code == CC))
        await db.commit()


async def test_two_workers_cannot_both_claim_one_due_routine_and_a_planned_time_has_one_run():
    await _wipe()
    try:
        async with async_session() as db:
            db.add(Customer(customer_code=CC, name="run scope probe", timezone="Europe/London"))
            await db.flush()
            task = await store.create(db, CC, owner_object_id="u-1", owner_name="Sam Lee", kind="schedule",
                                      title="Short products", when=dict(ONCE), tz=TZ, now=NOW, query_text="q")
            task.next_fire_at = NOW
            await db.commit()
            task_id = task.id
        async with async_session() as first, async_session() as second:
            claimed = [t.id for t in await store.claim_due(first, now=NOW) if t.customer_code == CC]
            waiting = [t.id for t in await store.claim_due(second, now=NOW) if t.customer_code == CC]
            assert (claimed, waiting) == ([task_id], [])
        # and should a second worker reach the same planned time anyway, the run row refuses it
        async with async_session() as db:
            db.add(TeamsTaskRun(task_id=task_id, customer_code=CC, planned_at=NOW, started_at=NOW))
            await db.commit()
        async with async_session() as db:
            db.add(TeamsTaskRun(task_id=task_id, customer_code=CC, planned_at=NOW, started_at=NOW))
            with pytest.raises(IntegrityError):
                await db.commit()
        async with async_session() as db:
            runs = (await db.execute(select(TeamsTaskRun.id).where(TeamsTaskRun.task_id == task_id))).all()
        assert len(runs) == 1
    finally:
        await _wipe()


async def test_a_watch_carries_the_label_of_its_own_company_and_site(space):
    from app.persistence.models.watch import Watch
    from app.services.watchlist import mirror as watch_mirror
    names = await scope_label.site_names(space, CC)
    on_site = Watch(company="701", site_id="BBB", kind="delivery", entity_id="D-1", label="D-1")
    whole = Watch(company="701", site_id=None, kind="product", entity_id="I-1", label="I-1")
    old = Watch(company=None, site_id="BBB", kind="delivery", entity_id="D-2", label="D-2")
    assert [watch_mirror.card(w, TZ, names=names)["scope_label"] for w in (on_site, whole, old)] == [
        "Company 701 · Beta", "Company 701 · All sites", None]
