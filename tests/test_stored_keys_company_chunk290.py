"""Chunk 290 (v2 phase 2, stage 2e): the stored keys of advisories and of deliveries at risk
carry the company.

An advisory was one row per data space and `dedup_key`; a delivery at risk one row per data space,
delivery number and departure date. Two companies of one data space can use the same warehouse
code, item, location and delivery number, so the second company's finding reopened and rewrote
the first one's row, and its delivery was taken for "already on the board". From this chunk both
keys hold the company (NULLS NOT DISTINCT, so the rows stored without one stay unique among
themselves), every lookup that finds a row by its key names the company, and the at-risk worker
evaluates each enabled company on its own. Made-up company numbers on purpose.

Pinned here
-----------
    database    both unique keys hold the company
    advisories  the same key under two companies is two rows; one company's run never resolves,
                reopens or rewrites the other's; a space without companies works as before
    deliveries  the same number and day under two companies is two rows; a closed row of one
                does not hide the other's; a row is refreshed from its own company's state only
    worker      the at-risk worker evaluates the enabled company only, none when none is enabled
    lookups     a check, an explanation and a task find the delivery of their own company
"""
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select, text

from app.config.database import async_session
from app.persistence.models.advisory import Advisory
from app.persistence.models.analytics_at_risk import AnalyticsAtRiskDelivery
from app.persistence.models.customer import Customer
from app.persistence.models.tenant_company import NOT_CONFIGURED, TenantCompany
from app.services import scoped_data
from app.services.advisories import explain, store
from app.services.advisories.registry import Finding
from app.services.analytics_at_risk import check_store, delivery_store, model, runner
from app.services.scoped_data import DataScope
from tests import at_risk_fixtures as fx
from tests.company_fixtures import enabled_company

CC = "test_c290"
NOW = datetime(2026, 10, 2, 8, 0, tzinfo=timezone.utc)
DEP = datetime(2026, 10, 2, 10, 30, tzinfo=timezone.utc)  # 11:30 in London


# ==================================================== 1. the database


async def _key_columns(db, name: str) -> str:
    return await db.scalar(text("select pg_get_constraintdef(oid) from pg_constraint where conname = :n"),
                           {"n": name})


async def test_both_unique_keys_hold_the_company(db):
    assert await _key_columns(db, "uq_advisories_dedup") == (
        "UNIQUE NULLS NOT DISTINCT (customer_code, company, dedup_key)")
    assert await _key_columns(db, "uq_analytics_at_risk_deliveries_key") == (
        "UNIQUE NULLS NOT DISTINCT (customer_code, company, delivery_number, departure_date)")


# ==================================================== 2. advisories


def _finding(company: str | None, title: str, key: str = "count:ITEM-1:A-03-04") -> Finding:
    return Finding(dedup_key=key, severity="high", title=title, site_id="AAA", company=company)


async def _advisories(db) -> dict[str | None, tuple[str, str]]:
    rows = (await db.execute(select(Advisory).where(Advisory.customer_code == CC))).scalars()
    return {r.company: (r.status, r.title) for r in rows}


@pytest.fixture
async def space(db):
    db.add(Customer(customer_code=CC, name="stored keys probe", timezone="Europe/London"))
    await db.flush()
    return db


async def test_the_same_key_under_two_companies_is_two_advisories(space):
    db = space
    assert await store.reconcile(db, CC, "stock", [_finding("701", "of 701")], now=NOW, company="701") == (1, 0)
    assert await store.reconcile(db, CC, "stock", [_finding("702", "of 702")], now=NOW, company="702") == (1, 0)
    assert await _advisories(db) == {"701": ("open", "of 701"), "702": ("open", "of 702")}


async def test_one_companys_run_never_resolves_the_others_advisory(space):
    db = space
    await store.reconcile(db, CC, "stock", [_finding("701", "of 701")], now=NOW, company="701")
    # the run of 702 finds nothing: it clears nothing of 701
    assert await store.reconcile(db, CC, "stock", [], now=NOW, company="702") == (0, 0)
    assert await _advisories(db) == {"701": ("open", "of 701")}
    # and 701's own empty run does clear it
    assert await store.reconcile(db, CC, "stock", [], now=NOW, company="701") == (0, 1)


async def test_one_companys_finding_never_reopens_the_others_resolved_advisory(space):
    db = space
    await store.reconcile(db, CC, "stock", [_finding("701", "of 701")], now=NOW, company="701")
    await store.reconcile(db, CC, "stock", [], now=NOW, company="701")
    await store.reconcile(db, CC, "stock", [_finding("702", "of 702")], now=NOW, company="702")
    assert await _advisories(db) == {"701": ("resolved", "of 701"), "702": ("open", "of 702")}


async def test_a_space_without_companies_reconciles_as_before(space):
    db = space
    assert await store.reconcile(db, CC, "stock", [_finding(None, "first")], now=NOW) == (1, 0)
    assert await store.reconcile(db, CC, "stock", [_finding(None, "again")], now=NOW) == (0, 0)
    assert await store.reconcile(db, CC, "stock", [], now=NOW) == (0, 1)
    assert await store.reconcile(db, CC, "stock", [_finding(None, "back")], now=NOW) == (1, 0)
    assert await _advisories(db) == {None: ("open", "back")}


# ==================================================== 3. deliveries at risk, the store


def _state(company: str | None, *, picked: int = 0, number: str = "D-100") -> model.DeliveryState:
    return model.DeliveryState(
        delivery_number=number, route="R1", customer_name="Shop", customer_number="1", departure_at=DEP,
        lines_expected=5, lines_confirmed=picked, lines_picked=picked, lines_short=0, packages_created=0,
        packages_loaded=0, last_pick_at=None, last_load_at=None, warehouse="AAA", company=company)


async def _apply(db, company: str | None, **state) -> delivery_store.ApplyStats:
    return await delivery_store.apply(db, CC, [_state(company, **state)], now=NOW, tz=fx.LONDON,
                                      clock_for=fx.clock_before_departure(0), rule_version="t",
                                      company=company)


async def _deliveries(db) -> dict[str | None, tuple[str, int]]:
    rows = (await db.execute(select(AnalyticsAtRiskDelivery).where(
        AnalyticsAtRiskDelivery.customer_code == CC))).scalars()
    return {r.company: (r.status, r.lines_picked) for r in rows}


async def test_the_same_delivery_number_under_two_companies_is_two_rows(space):
    db = space
    assert (await _apply(db, "701", picked=1)).created == 1
    assert (await _apply(db, "702", picked=4)).created == 1
    assert await _deliveries(db) == {"701": ("open", 1), "702": ("open", 4)}
    # the next pass refreshes each company's own row and makes no third one
    assert (await _apply(db, "701", picked=2)).created == 0
    assert await _deliveries(db) == {"701": ("open", 2), "702": ("open", 4)}


async def test_a_closed_row_of_one_company_does_not_hide_the_others_delivery(space):
    db = space
    await _apply(db, "701", picked=5)
    (await db.scalar(select(AnalyticsAtRiskDelivery).where(AnalyticsAtRiskDelivery.customer_code == CC))).status = "closed"
    await db.flush()
    assert (await _apply(db, "701", picked=5)).created == 0  # closed for this departure already
    assert (await _apply(db, "702", picked=3)).created == 1
    assert await _deliveries(db) == {"701": ("closed", 5), "702": ("open", 3)}


async def test_closing_refreshes_a_row_from_its_own_companys_state_only(space):
    db = space
    await _apply(db, "701", picked=1)
    await _apply(db, "702", picked=1)
    # only 702's latest state is known at closing time: 701's row closes on what it stored
    states = {("702", "D-100"): _state("702", picked=5)}
    closed = await delivery_store.close_due(db, CC, states, now=DEP + timedelta(hours=5),
                                            grace=timedelta(minutes=30), tz=fx.LONDON)
    assert closed == 2
    assert await _deliveries(db) == {"701": ("closed", 1), "702": ("closed", 5)}


# ==================================================== 4. the worker


async def _plant_two_companies(*companies_enabled: str, recorded: tuple[str, ...] = ()) -> None:
    await fx.wipe(CC)
    await fx.seed_tenant(CC)
    async with async_session() as db:
        for company in companies_enabled:
            db.add(enabled_company(CC, company))
        for company in recorded:
            db.add(TenantCompany(customer_code=CC, company=company, state=NOT_CONFIGURED,
                                 first_seen_at=NOW, last_seen_at=NOW))
        await db.commit()
    t0 = DEP - timedelta(hours=7)
    facts = []
    for company, delivery in (("701", "29616"), ("702", "29700")):
        route = fx.route_fact(CC, delivery, route="BRI03", dep_date="20261002", dep_time="1130", when=t0)
        route.company = company
        facts.append(route)
    await fx.plant(facts)
    await fx.settle(CC)


async def _board() -> dict[str, str | None]:
    async with async_session() as db:
        rows = (await db.execute(select(AnalyticsAtRiskDelivery).where(
            AnalyticsAtRiskDelivery.customer_code == CC))).scalars()
        return {r.delivery_number: r.company for r in rows}


async def test_the_worker_evaluates_the_enabled_company_only():
    await _plant_two_companies("701")
    try:
        result = await runner.evaluate_tenant(CC, now=DEP - timedelta(hours=6))
        assert result["status"] == "completed" and result["evaluated"] == 1
        assert await _board() == {"29616": "701"}
    finally:
        await fx.wipe(CC)


async def test_the_worker_evaluates_nothing_while_no_company_is_enabled():
    await _plant_two_companies(recorded=("701", "702"))
    try:
        result = await runner.evaluate_tenant(CC, now=DEP - timedelta(hours=6))
        assert result["status"] == "completed" and result["evaluated"] == 0
        assert await _board() == {}
    finally:
        await fx.wipe(CC)


# ==================================================== 5. lookups by key


async def test_a_check_and_an_explanation_find_the_delivery_of_their_own_company(space):
    db = space
    await _apply(db, "701", picked=1)
    await _apply(db, "702", picked=4)
    day = DEP.astimezone(fx.LONDON).date()
    assert (await check_store.find(db, CC, "D-100", departure_date=day, company="702")).lines_picked == 4
    assert (await check_store.find(db, CC, "D-100", company="701")).lines_picked == 1
    source = {"delivery_number": "D-100", "departure_date": day.isoformat()}
    facts = await explain.delivery_facts(db, CC, source, fx.LONDON, company="702")
    assert facts is not None and facts["lines_picked"] == 4


async def test_the_company_of_a_session_or_of_the_space_is_one_helper(space):
    db = space
    db.add(enabled_company(CC, "701"))
    await db.flush()
    assert await scoped_data.company_for(db, CC) == "701"
    async with scoped_data.open_session(async_session, DataScope(CC, all_sites=True, company="702")) as limited:
        assert await scoped_data.company_for(limited, CC) == "702"


# ==================================================== 6. watches


async def _enable(db, company: str) -> None:
    """Make `company` the one enabled company of the test space."""
    from sqlalchemy import update

    from app.persistence.models.tenant_company import ENABLED
    await db.execute(update(TenantCompany).where(TenantCompany.customer_code == CC).values(state=NOT_CONFIGURED))
    row = await db.scalar(select(TenantCompany).where(TenantCompany.customer_code == CC, TenantCompany.company == company))
    if row is None:
        db.add(enabled_company(CC, company))
    else:
        row.state = ENABLED
    await db.flush()


async def _watch(db, label: str):
    from app.services.watchlist import store as watches
    return await watches.add(db, CC, owner_object_id="u-1", owner_name="Sam Lee", kind="delivery", entity_id="D-100",
                             entity_ref={}, label=label, site_id="AAA", alert={}, until=None, via="tab", now=NOW)


async def _listed(db) -> list[tuple[str | None, str]]:
    from app.services.watchlist import store as watches
    return [(w.company, w.label) for w in await watches.active_for_owner(db, CC, "u-1")]


async def test_a_watch_belongs_to_the_company_enabled_when_it_was_added(space):
    db = space
    await _enable(db, "701")
    first, is_new = await _watch(db, "D-100 of 701")
    assert (first.company, is_new) == ("701", True)
    assert (await _watch(db, "again"))[1] is False
    # the Admin enables 702 instead: 701's watch is not listed, and the same number can be watched
    await _enable(db, "702")
    assert await _listed(db) == []
    second, is_new = await _watch(db, "D-100 of 702")
    assert (second.company, is_new, second.id != first.id) == ("702", True, True)
    assert await _listed(db) == [("702", "D-100 of 702")]
    # back on 701 the first watch is the person's again, untouched
    await _enable(db, "701")
    assert await _listed(db) == [("701", "D-100 of 701")]


async def test_a_watch_stored_before_watches_had_a_company_stays_listed(space):
    from app.persistence.models.watch import Watch
    db = space
    await _enable(db, "701")
    db.add(Watch(customer_code=CC, owner_object_id="u-1", kind="delivery", entity_id="D-100", label="old",
                 status="active", created_at=NOW, updated_at=NOW))
    await db.flush()
    assert await _listed(db) == [(None, "old")]
    assert (await _watch(db, "same thing"))[1] is False  # the old watch is found, no second one


async def test_the_watch_tick_checks_the_enabled_companys_watches_only(space):
    from app.persistence.models.watch import Watch
    from app.services.watchlist import runner as watch_runner
    watches = [Watch(company=c, label=str(c)) for c in ("701", "702", None)]
    assert [w.label for w in watch_runner.of_company(watches, "702")] == ["702", "None"]
    assert len(watch_runner.of_company(watches, None)) == 3


async def test_the_active_watch_key_holds_the_company(space):
    definition = await space.scalar(text("select indexdef from pg_indexes where indexname = 'uq_watches_active'"))
    # chunk 313 adds the site beside the company, so a product is watched once per site
    assert "(customer_code, owner_object_id, company, site_id, kind, entity_id) NULLS NOT DISTINCT" in definition
    assert "WHERE" in definition and "active" in definition


# ==================================================== 7. the watches stored before they had a company


async def _old_watch(db, entity: str = "D-100", status: str = "active") -> None:
    from app.persistence.models.watch import Watch
    db.add(Watch(customer_code=CC, owner_object_id="u-1", kind="delivery", entity_id=entity, label=entity,
                 status=status, created_at=NOW, updated_at=NOW))
    await db.flush()


async def _fact_of(db, company: str | None) -> None:
    import uuid

    from app.persistence.models.analytics_fact import AnalyticsFact
    db.add(AnalyticsFact(customer_code=CC, source_transaction_id=uuid.uuid4(), source_started_at=NOW,
                         event_time=NOW, source_version_hash="h" * 64, item_number="i", company=company,
                         warehouse="AAA"))
    await db.flush()


async def test_old_watches_take_the_enabled_company_when_it_is_the_only_one_the_data_names(space):
    from app.services.watchlist import company_backfill
    db = space
    await _enable(db, "701")
    await _old_watch(db)
    await _fact_of(db, "701")
    await _fact_of(db, None)  # a call with no company (a server check) does not block it
    assert await company_backfill.fill(db, CC, dry_run=True) == ("701", 1)
    assert await _listed(db) == [(None, "D-100")]
    assert await company_backfill.fill(db, CC) == ("701", 1)
    assert await _listed(db) == [("701", "D-100")]


async def test_only_active_old_watches_are_tagged_and_ended_ones_stay_as_they_are(space):
    # owner's decision, 5 Dec 2026: the ended watches keep no company
    from app.persistence.models.watch import Watch
    from app.services.watchlist import company_backfill
    db = space
    await _enable(db, "701")
    await _old_watch(db)
    await _old_watch(db, "D-200", status="ended")
    await _fact_of(db, "701")
    assert await company_backfill.fill(db, CC, dry_run=True) == ("701", 1)
    assert await company_backfill.fill(db, CC) == ("701", 1)
    rows = (await db.execute(select(Watch.entity_id, Watch.status, Watch.company).where(
        Watch.customer_code == CC).order_by(Watch.entity_id))).all()
    assert [tuple(r) for r in rows] == [("D-100", "active", "701"), ("D-200", "ended", None)]


async def test_old_watches_stay_untagged_when_the_data_names_two_companies_or_none_is_enabled(space):
    from app.services.watchlist import company_backfill
    db = space
    await _old_watch(db)
    await _fact_of(db, "701")
    assert await company_backfill.fill(db, CC) == (None, 0)  # no company enabled
    await _enable(db, "701")
    await _fact_of(db, "702")
    assert await company_backfill.fill(db, CC) == (None, 0)  # the data names two companies
    assert await _listed(db) == [(None, "D-100")]
