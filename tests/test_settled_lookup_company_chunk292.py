"""Chunk 292 (v2 phase 2, stage 2e): settled rows and lookup values are kept per company.

A settled row was one row per data space, settlement and key (a delivery number, a pick line's
reporting number); a lookup value one per data space, lookup, key and attribute. Both numbers are
a WMS company's own, so two companies of one data space that use the same number were folded
into one delivery, one pick line and one customer name. From this chunk the calls of a key are
settled one company at a time, a lookup value belongs to the company of the call that told it,
and both unique keys hold the company (NULLS NOT DISTINCT). Made-up company numbers on purpose.

Pinned here
-----------
    database   both unique keys hold the company; lookup values carry one
    settle     the same delivery number and the same pick line under two companies are two rows
               each, with their own figures; calls that name no company settle on their own and
               into no company's row; a key whose calls gain a company loses its untagged row
    scope      a company session reads its own row of a shared key
    lookups    a value is harvested with its call's company; the same key under two companies
               keeps both values and is no conflict; each company resolves its own; a company
               session reads its own values only
    at risk    with one delivery number in two companies, the board row of the enabled company
               counts its own lines and its own picks only
    backfill   stored lookup values take a company only when every call of the space names it
"""
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select, text, update

from app.config.database import async_session
from app.persistence.models.analytics_at_risk import AnalyticsAtRiskDelivery
from app.persistence.models.analytics_fact import AnalyticsFact
from app.persistence.models.analytics_lookup import AnalyticsLookupValue
from app.persistence.models.analytics_settlement import AnalyticsSettledRow
from app.services import scoped_data
from app.services.analytics import lookup as lk
from app.services.analytics import lookup_company_backfill, lookup_store, settle_store
from app.services.analytics_at_risk import runner
from app.services.scoped_data import DataScope
from tests import at_risk_fixtures as fx
from tests.company_fixtures import enabled_company

CC = "test_c292"
DEP = datetime(2026, 10, 2, 10, 30, tzinfo=timezone.utc)  # 11:30 in London
T0 = DEP - timedelta(hours=7)


@pytest.fixture(autouse=True)
async def clean():
    await fx.wipe(CC)
    await fx.seed_tenant(CC)
    yield
    await fx.wipe(CC)


def _of(company: str | None, fact: AnalyticsFact) -> AnalyticsFact:
    fact.company = company
    return fact


def _route(company: str | None, delivery: str = "29616", *, customer: str = "Shop") -> AnalyticsFact:
    return _of(company, fx.route_fact(CC, delivery, route="BRI03", dep_date="20261002", dep_time="1130",
                                      when=T0, customer_name=customer))


def _pick(company: str | None, picked: str, *, rep: str = "600001", delivery: str = "29616",
          minutes: int = 10) -> AnalyticsFact:
    return _of(company, fx.pick_fact(CC, delivery, rep, T0 + timedelta(minutes=minutes), expected="9",
                                     picked=picked))


async def _settled(settlement: str) -> dict[tuple[str | None, str], dict]:
    async with async_session() as db:
        rows = (await db.execute(select(AnalyticsSettledRow).where(
            AnalyticsSettledRow.customer_code == CC, AnalyticsSettledRow.settlement == settlement))).scalars()
        return {(r.company, r.key): dict(r.attributes) for r in rows}


# ==================================================== 1. the database


async def test_both_unique_keys_hold_the_company(db):
    async def key(name: str) -> str:
        return await db.scalar(text("select pg_get_constraintdef(oid) from pg_constraint where conname = :n"),
                               {"n": name})

    assert await key("uq_analytics_settled_rows_key") == (
        "UNIQUE NULLS NOT DISTINCT (customer_code, settlement, company, key)")
    assert await key("uq_analytics_lookup_values_key") == (
        "UNIQUE NULLS NOT DISTINCT (customer_code, company, lookup, key, attribute, valid_from)")


# ==================================================== 2. settling


async def test_the_same_delivery_and_pick_line_under_two_companies_stay_two_rows():
    await fx.plant([_route("701", customer="Shop of 701"), _route("702", customer="Shop of 702"),
                    _pick("701", "2"), _pick("701", "3", minutes=12), _pick("702", "7")])
    await fx.settle(CC)
    releases = await _settled(fx.PICK_SETTLEMENT_NAME)
    assert {k: (v["picked"], v["calls"]) for k, v in releases.items()} == {
        ("701", "600001"): ("5", "2"), ("702", "600001"): ("7", "1")}
    routes = await _settled(fx.ROUTE_SETTLEMENT_NAME)
    assert {k: v["resp.CustomerName"] for k, v in routes.items()} == {
        ("701", "29616"): "Shop of 701", ("702", "29616"): "Shop of 702"}


async def test_the_fold_hook_settles_each_company_on_its_own():
    facts = [_pick("701", "2"), _pick("702", "7")]
    await fx.plant(facts)
    async with async_session() as db:
        touched = [{c.name: getattr(f, c.name) for c in AnalyticsFact.__table__.columns} for f in facts]
        written = await settle_store.settle_touched(db, CC, touched)
        await db.commit()
    assert written[fx.PICK_SETTLEMENT_NAME] == 2
    # a later call of 701 changes 701's row and leaves 702's as it was
    later = _pick("701", "1", minutes=30)
    await fx.plant([later])
    async with async_session() as db:
        await settle_store.settle_touched(
            db, CC, [{c.name: getattr(later, c.name) for c in AnalyticsFact.__table__.columns}])
        await db.commit()
    releases = await _settled(fx.PICK_SETTLEMENT_NAME)
    assert {k: v["picked"] for k, v in releases.items()} == {("701", "600001"): "3", ("702", "600001"): "7"}


async def test_calls_that_name_no_company_settle_on_their_own():
    await fx.plant([_pick("701", "2"), _pick(None, "4", minutes=15)])
    await fx.settle(CC)
    releases = await _settled(fx.PICK_SETTLEMENT_NAME)
    assert {k: v["picked"] for k, v in releases.items()} == {("701", "600001"): "2", (None, "600001"): "4"}


async def test_a_key_whose_calls_gain_a_company_loses_its_untagged_row():
    await fx.plant([_pick(None, "4")])
    await fx.settle(CC)
    assert list(await _settled(fx.PICK_SETTLEMENT_NAME)) == [(None, "600001")]
    async with async_session() as db:
        await db.execute(update(AnalyticsFact).where(AnalyticsFact.customer_code == CC).values(company="701"))
        await db.commit()
    await fx.settle(CC)
    assert {k: v["picked"] for k, v in (await _settled(fx.PICK_SETTLEMENT_NAME)).items()} == {
        ("701", "600001"): "4"}


async def test_a_company_session_reads_its_own_row_of_a_shared_key():
    await fx.plant([_pick("701", "2"), _pick("702", "7")])
    await fx.settle(CC)
    for company, picked in (("701", "2"), ("702", "7")):
        async with scoped_data.open_session(async_session, DataScope(CC, all_sites=True, company=company)) as db:
            calls, row = await settle_store.read_key(db, CC, fx.PICK_RELEASE, ("600001",))
            assert {c["company"] for c in calls} == {company} and str(row.values["picked"]) == picked


# ==================================================== 3. lookup values


def _seen(company: str | None, value: str, *, key: str = "29616", at: datetime = T0) -> lk.Observation:
    return lk.Observation(lookup="delivery", key=key, attribute="customer_name", value=value, at=at,
                          source_method="GetNextDeliveryByRoute", company=company)


DELIVERY = lk.Lookup(name="delivery", key_field="delivery_number", attributes=(
    lk.Attribute(name="customer_name", sources=(
        lk.Source(method="GetNextDeliveryByRoute", key_field="resp.DeliveryNumber",
                  value_field="resp.CustomerName"),)),))


def test_a_value_is_harvested_with_the_company_of_its_call():
    rows = [{"method": "GetNextDeliveryByRoute", "event_time": T0, "company": company,
             "attributes": {"resp.DeliveryNumber": "29616", "resp.CustomerName": name}}
            for company, name in (("701", "Shop of 701"), ("702", "Shop of 702"), (None, "No company"))]
    assert [(o.company, o.value) for o in lk.harvest(rows, [DELIVERY])] == [
        ("701", "Shop of 701"), ("702", "Shop of 702"), (None, "No company")]


def test_a_list_value_is_harvested_with_the_company_of_its_call():
    pick_line = lk.Lookup(name="pick line", key_field="attr:ReportingNumber", attributes=(
        lk.Attribute(name="DeliveryNumber", sources=(
            lk.Source(method="ListPickLinesByUser", key_field="ReportingNumber", value_field="DeliveryNumber",
                      list=True),)),))
    rows = [{"id": 1, "method": "ListPickLinesByUser", "event_time": T0, "company": "702"}]
    entries = {1: [("response", {"response": [{"ReportingNumber": "600001", "DeliveryNumber": "29616"}]})]}
    assert [(o.company, o.key, o.value) for o in lk.harvest_lists(rows, entries, [pick_line])] == [
        ("702", "600001", "29616")]


async def _values() -> dict[str | None, str]:
    async with async_session() as db:
        rows = (await db.execute(select(AnalyticsLookupValue).where(
            AnalyticsLookupValue.customer_code == CC, AnalyticsLookupValue.lookup == "delivery"))).scalars()
        return {r.company: r.value for r in rows}


async def test_the_same_key_under_two_companies_keeps_both_values_and_is_no_conflict():
    async with async_session() as db:
        first = await lookup_store.record(db, CC, [_seen("701", "Shop of 701"), _seen("702", "Shop of 702")],
                                          {"delivery": DELIVERY})
        again = await lookup_store.record(db, CC, [_seen("702", "Shop of 702", at=T0 + timedelta(hours=1))],
                                          {"delivery": DELIVERY})
        await db.commit()
    assert (first["inserted"], first["conflicts"]) == (2, 0)
    assert (again["inserted"], again["extended"], again["conflicts"]) == (0, 1, 0)
    assert await _values() == {"701": "Shop of 701", "702": "Shop of 702"}


async def test_each_company_resolves_its_own_value():
    async with async_session() as db:
        await lookup_store.record(db, CC, [_seen("701", "Shop of 701"), _seen("702", "Shop of 702"),
                                           _seen(None, "No company")], {"delivery": DELIVERY})
        await db.commit()
        for company, name in (("701", "Shop of 701"), ("702", "Shop of 702"), (None, "No company")):
            resolver = await lookup_store.resolver(db, CC, {"delivery": ["29616"]}, company=company)
            assert resolver.value("delivery", "29616", "customer_name", T0) == name
    # a session limited to a company needs no argument: it reads that company's values only
    async with scoped_data.open_session(async_session, DataScope(CC, all_sites=True, company="702")) as db:
        resolver = await lookup_store.resolver(db, CC, {"delivery": ["29616"]})
        assert resolver.value("delivery", "29616", "customer_name", T0) == "Shop of 702"


# ==================================================== 4. deliveries at risk, end to end


async def test_one_delivery_number_in_two_companies_is_judged_on_the_enabled_companys_lines():
    async with async_session() as db:
        db.add(enabled_company(CC, "701"))
        await db.commit()
    lines_701 = fx.pick_line_values(CC, "29616", ["600001", "600002"])
    lines_702 = fx.pick_line_values(CC, "29616", ["600001", "600002", "600003", "600004"])
    for company, values in (("701", lines_701), ("702", lines_702)):
        for value in values:
            value.company = company
    await fx.plant([*lines_701, *lines_702])
    await fx.plant([_route("701"), _route("702"),
                    _pick("701", "9", rep="600001"),
                    _pick("702", "9", rep="600001"), _pick("702", "9", rep="600002", minutes=12),
                    _pick("702", "9", rep="600003", minutes=14)])
    await fx.settle(CC)
    result = await runner.evaluate_tenant(CC, now=DEP - timedelta(hours=6))
    assert result["status"] == "completed" and result["evaluated"] == 1
    async with async_session() as db:
        row = await db.scalar(select(AnalyticsAtRiskDelivery).where(AnalyticsAtRiskDelivery.customer_code == CC))
    # 701's delivery has two lines and one picked; 702's four lines and three picks are not added in
    assert (row.company, row.delivery_number, row.lines_expected, row.lines_picked) == ("701", "29616", 2, 1)


# ==================================================== 5. the stored lookup values


async def _plant_untagged_value() -> None:
    """A stored customer name with no company, under a declared lookup that reads the routing call."""
    from app.persistence.models.analytics_lookup import AnalyticsLookup
    async with async_session() as db:
        db.add(AnalyticsLookup(customer_code=CC, name=DELIVERY.name, description="probe",
                               key_field=DELIVERY.key_field, attributes=lookup_store.to_row(DELIVERY),
                               enabled=True))
        await lookup_store.record(db, CC, [_seen(None, "Shop")], {"delivery": DELIVERY})
        await db.commit()


async def test_stored_lookup_values_take_the_company_when_every_call_names_that_one_company():
    await _plant_untagged_value()
    await fx.plant([_route("701"), _route("701", "29700")])
    async with async_session() as db:
        dry = await lookup_company_backfill.fill(db, CC, dry_run=True)
        assert (dry.company, dry.tagged) == ("701", 1) and await _values() == {None: "Shop"}
        report = await lookup_company_backfill.fill(db, CC)
        await db.commit()
    assert (report.company, report.tagged) == ("701", 1)
    assert await _values() == {"701": "Shop"}


@pytest.mark.parametrize("other", ["702", None])
async def test_stored_lookup_values_stay_untagged_when_the_calls_are_not_one_companys(other):
    await _plant_untagged_value()
    await fx.plant([_route("701"), _route(other, "29700")])
    async with async_session() as db:
        report = await lookup_company_backfill.fill(db, CC)
        await db.commit()
    assert (report.company, report.tagged) == (None, 0)
    assert await _values() == {None: "Shop"}


async def test_a_call_that_carries_no_key_does_not_stop_the_tagging():
    # measured on the live server on 5 Dec 2026: one failed label print of 24 Sep names no company
    # and carries no delivery number or any other field, so it told no lookup value
    await _plant_untagged_value()
    empty = _route(None, "x")
    empty.attributes = {"__norm_v": 2}
    empty.status = "error"
    await fx.plant([_route("701"), empty])
    async with async_session() as db:
        report = await lookup_company_backfill.fill(db, CC)
        await db.commit()
    assert (report.company, report.tagged) == ("701", 1)
