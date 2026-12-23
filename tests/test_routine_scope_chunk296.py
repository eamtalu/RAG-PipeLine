"""Chunk 296 (routines and watches by company, site and user, step 1): a routine saves the
company and the sites it is about.

A routine named its owner and at most one site; "no site" meant "whatever sites its owner has
when it runs", and the company was whichever one was enabled at that moment. From this chunk a
routine saves its company and a fixed list of sites when it is made (owner's decision, 5 Dec
2026). A run reads the saved sites its owner still has, never a site gained later, and never
another company: when the saved company is not the one its owner reads now, or no saved site is
left, the run is skipped with the reason. Made-up company numbers on purpose.

Pinned here
-----------
    saving    made on one site -> that site ; made on All sites -> the owner's sites of that
              moment, as a fixed list ; the enabled company is saved with it
    running   the saved sites the owner still has ; a site gained later is not read ; a lost
              site drops out ; another company enabled, or no saved site left -> skipped, with
              the reason, and the question is not asked
    copies    a copy for a colleague takes the receiver's own scope, never the sender's ; "copy
              as new" keeps the routine's own
    old rows  a routine saved before this chunk runs as it did ; the tagging gives the named
              company and site to the untagged ones without touching their status or destination
"""
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select, text, update

from app.persistence.models.customer import Customer
from app.persistence.models.task import TeamsTask, TeamsTaskRun
from app.persistence.models.tenant_company import ENABLED, NOT_CONFIGURED, TenantCompany
from app.persistence.repositories.site_repository import SiteRepository
from app.services.access import AccessRecord
from app.services.tasks import proposals, runner, scope_backfill, store
from app.services.tasks import scope as routine_scope
from tests.company_fixtures import enabled_company

CC = "test_c296"
TZ = ZoneInfo("Europe/London")
NOW = datetime(2026, 10, 2, 8, 0, tzinfo=timezone.utc)
ONCE = {"kind": "once", "at": (NOW + timedelta(hours=1)).isoformat()}
CAPS = {"ask": "allowed", "view_own_site": "allowed", "view_all_sites": "allowed"}


def _person(*sites: str, all_sites: bool = False, object_id: str = "u-1") -> AccessRecord:
    return AccessRecord(CC, object_id, "Sam Lee", "supervisor", "Supervisor", "active", all_sites,
                        tuple(sites), CAPS)


@pytest.fixture
async def space(db):
    db.add(Customer(customer_code=CC, name="routine scope probe", timezone="Europe/London"))
    await db.flush()
    db.add(enabled_company(CC, "701"))
    for order, (site, name) in enumerate((("AAA", "Alpha"), ("BBB", "Beta"), ("CCC", "Gamma"))):
        await SiteRepository(db).upsert(CC, site, name, sort_order=order)
    await db.flush()
    return db


async def _routine(db, record: AccessRecord, site_id: str | None, **over) -> TeamsTask:
    company, sites = await routine_scope.saved_for(db, record, CC, site_id)
    return await store.create(
        db, CC, owner_object_id=record.object_id, owner_name=record.display_name, kind="schedule",
        title="Short products", when=dict(ONCE), tz=TZ, now=NOW, query_text="what is short today?",
        site_id=site_id, company=company, site_ids=sites, **over)


async def _enable(db, company: str) -> None:
    await db.execute(update(TenantCompany).where(TenantCompany.customer_code == CC).values(state=NOT_CONFIGURED))
    row = await db.scalar(select(TenantCompany).where(TenantCompany.customer_code == CC,
                                                      TenantCompany.company == company))
    if row is None:
        db.add(enabled_company(CC, company))
    else:
        row.state = ENABLED
    await db.flush()


# ==================================================== 1. saving


async def test_a_routine_made_on_one_site_saves_that_site_and_the_enabled_company(space):
    task = await _routine(space, _person("AAA", "BBB"), "AAA")
    assert (task.company, task.site_ids, task.site_id) == ("701", ["AAA"], "AAA")
    shown = store.task_payload(task, TZ)
    assert (shown["company"], shown["site_ids"]) == ("701", ["AAA"])


async def test_a_routine_made_on_all_sites_saves_the_owners_sites_of_that_moment(space):
    some = await _routine(space, _person("BBB", "AAA"), None)
    assert (some.company, some.site_ids, some.site_id) == ("701", ["AAA", "BBB"], None)
    every = await _routine(space, _person(all_sites=True, object_id="u-2"), None)
    assert every.site_ids == ["AAA", "BBB", "CCC"]


async def test_the_database_holds_the_two_columns(db):
    columns = {name for (name,) in (await db.execute(text(
        "select column_name from information_schema.columns where table_name = 'teams_tasks'"))).all()}
    assert {"company", "site_ids"} <= columns


# ==================================================== 2. running


async def test_a_run_reads_the_saved_sites_the_owner_still_has(space):
    task = await _routine(space, _person("AAA", "BBB"), None)
    # still both
    decided = await routine_scope.for_run(space, task, _person("AAA", "BBB"))
    assert (decided.site_ids, decided.dropped, decided.reason) == (("AAA", "BBB"), (), None)
    # BBB was taken away, CCC was given: the run reads AAA only
    decided = await routine_scope.for_run(space, task, _person("AAA", "CCC"))
    assert (decided.site_ids, decided.dropped, decided.reason) == (("AAA",), ("BBB",), None)
    # an owner who now has every site still reads only what the routine saved
    decided = await routine_scope.for_run(space, task, _person(all_sites=True))
    assert decided.site_ids == ("AAA", "BBB")


async def test_a_run_is_refused_when_no_saved_site_is_left_or_the_company_is_another(space):
    task = await _routine(space, _person("AAA"), "AAA")
    gone = await routine_scope.for_run(space, task, _person("BBB"))
    assert gone.site_ids == () and gone.reason == "its owner no longer has access to Alpha"
    await _enable(space, "702")
    other = await routine_scope.for_run(space, task, _person("AAA"))
    assert other.reason == "it belongs to company 701, which is not the company in use now"


async def test_a_refused_run_is_skipped_with_the_reason_and_asks_nothing(space, monkeypatch):
    task = await _routine(space, _person("AAA"), "AAA")
    asked = []

    async def run_query(t):
        asked.append(t.id)
        return {"answer": "figures", "blocks": []}

    async def record_now(db, customer_code, object_id):
        return _person("BBB")

    monkeypatch.setattr(runner.access, "access_record_for", record_now)
    task.next_fire_at = NOW
    run = await runner.fire(space, task, now=NOW, tz=TZ, run_query=run_query, enqueue=None,
                            catch_up=timedelta(hours=6))
    assert (run.outcome, asked) == ("skipped", [])
    assert run.text == "skipped: its owner no longer has access to Alpha"
    assert task.last_result["outcome"] == "skipped"


async def test_a_run_inside_its_scope_asks_within_the_saved_sites(space, monkeypatch):
    task = await _routine(space, _person("AAA", "BBB"), None)

    async def record_now(db, customer_code, object_id):
        return _person("AAA", "BBB", "CCC")

    monkeypatch.setattr(runner.access, "access_record_for", record_now)
    task.next_fire_at = NOW
    run = await runner.fire(space, task, now=NOW, tz=TZ, run_query=lambda t: _answer(), enqueue=None,
                            catch_up=timedelta(hours=6))
    assert run.outcome == "sent"
    # what the question runner narrows the owner's scope to: the saved list, not the owner's sites
    assert routine_scope.within_for(task, None).site_ids == ("AAA", "BBB")
    assert routine_scope.within_for(task, None).all_sites is False


async def _answer() -> dict:
    return {"answer": "42 short", "blocks": []}


# ==================================================== 3. copies


async def test_a_copy_for_a_colleague_takes_the_receivers_own_scope(space):
    from app.persistence.models.task import TeamsTaskProposal
    receiver = _person("BBB", object_id="u-9")
    sent = TeamsTaskProposal(customer_code=CC, sender_object_id="u-1", sender_name="Sam Lee",
                             receiver_object_id="u-9", receiver_name="Alex Morgan", status="waiting",
                             fields={"kind": "schedule", "title": "Short products", "when": dict(ONCE),
                                     "query_text": "what is short today?"})
    space.add(sent)
    await space.flush()
    company, sites = await routine_scope.saved_for(space, receiver, CC, "BBB")
    task = await proposals.accept(space, sent, site_id="BBB", tz=TZ, now=NOW, company=company, site_ids=sites)
    assert (task.owner_object_id, task.company, task.site_ids, task.target, task.target_group_id) == (
        "u-9", "701", ["BBB"], "me", None)


async def test_copy_as_new_keeps_the_routines_own_scope(space):
    task = await _routine(space, _person("AAA", "BBB"), None)
    copy = await store.copy_from(space, task, overrides={}, tz=TZ, now=NOW, created_via="copy")
    assert (copy.company, copy.site_ids) == ("701", ["AAA", "BBB"])


# ==================================================== 4. the routines saved before


async def test_a_routine_saved_before_this_chunk_runs_as_it_did(space):
    old = await store.create(space, CC, owner_object_id="u-1", owner_name="Sam Lee", kind="schedule",
                             title="Old", when=dict(ONCE), tz=TZ, now=NOW, query_text="q")
    assert (old.company, old.site_ids) == (None, None)
    decided = await routine_scope.for_run(space, old, _person("AAA"))
    assert decided.reason is None and decided.is_legacy
    assert routine_scope.within_for(old, None) is None


async def test_the_tagging_names_company_and_site_and_touches_nothing_else(space):
    old = await store.create(space, CC, owner_object_id="u-1", owner_name="Sam Lee", kind="schedule",
                             title="Old", when=dict(ONCE), tz=TZ, now=NOW, query_text="q")
    old.status, old.pause_reason = "paused", "paused by its owner"
    tagged_already = await _routine(space, _person("BBB"), "BBB")
    await space.flush()
    assert await scope_backfill.fill(space, CC, company="701", site_id="AAA", dry_run=True) == 1
    assert await scope_backfill.fill(space, CC, company="701", site_id="AAA") == 1
    await space.refresh(old)
    assert (old.company, old.site_ids, old.site_id) == ("701", ["AAA"], "AAA")
    assert (old.status, old.pause_reason, old.target, old.target_group_id, old.next_fire_at is not None) == (
        "paused", "paused by its owner", "me", None, True)
    assert tagged_already.site_ids == ["BBB"]
    # a site the data space does not have is refused, nothing is guessed
    with pytest.raises(ValueError):
        await scope_backfill.fill(space, CC, company="701", site_id="ZZZ")
    # no run of this data space was made; another space's leftover runs are not this test's
    assert (await space.scalar(select(TeamsTaskRun.id).where(
        TeamsTaskRun.customer_code == CC).limit(1))) is None
