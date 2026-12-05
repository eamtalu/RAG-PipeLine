"""Chunk 282 (v2 phase 2, stage 2c): "logins" is a metric, rolled up per person per hour and day.

A sign-in (`CheckOperator`) carries its company and warehouse since chunk 281, so it can be
counted like any other call: one registry row, seeded for every data space beside consumption,
folded by the same worker into the same roll-up tables. A login is a sign-in that did not fail,
the same rule the people-by-day grid of Ask has used since step 41. No company number is
special: the fixtures use numbers on purpose different from the real ones.

Pinned here
-----------
    definition  the seed is valid, counts a sign-in that did not fail, and nothing else
    seed        every data space gets it beside consumption, once
    fold        one row per person and place at every grain; a sign-in with no place folds into
                a row with no place
    equal       the roll-up equals a direct count of the calls, per person per day
    scope       a company scope reads its own logins only, a site its own site's, and a login
                with no place is read by nobody
    spaces      the same company number in another data space is never added in
    conflict    a sign-in that loses its place is taken out of its company's roll-up
"""
import uuid
from datetime import date, datetime, timedelta, timezone

import pytest
from sqlalchemy import delete, func, select

from app.config.database import async_session
from app.persistence.models.analytics_fact import AnalyticsFact, AnalyticsFactLedger
from app.persistence.models.analytics_metric import AnalyticsMetric
from app.persistence.models.analytics_pending_window import AnalyticsPendingWindow
from app.persistence.models.analytics_quality_issue import AnalyticsQualityIssue
from app.persistence.models.analytics_record_fact import AnalyticsRecordFact
from app.persistence.models.analytics_rollup import (AnalyticsDailyRollup, AnalyticsHourlyRollup,
                                                     AnalyticsMonthlyRollup)
from app.persistence.models.analytics_tenant_state import AnalyticsTenantState
from app.persistence.models.analytics_transaction_registry import AnalyticsTransactionRegistry
from app.persistence.models.customer import Customer
from app.persistence.models.job import Job
from app.persistence.models.log_transaction import LogTransaction, LogTransactionStatus
from app.services import scoped_data
from app.services.analytics import consume as n3
from app.services.analytics import definition as d
from app.services.analytics import logins, registry
from app.services.mnp_log_ingestion.pipeline import sign_in_place
from app.services.scoped_data import DataScope

CC, OTHER = "test_c282_a", "test_c282_b"
#: 10 Sep 2026 09:00 UTC = 10:00 in London; every call below is on this one London day.
T0 = datetime(2026, 9, 10, 9, 0, tzinfo=timezone.utc)
DAY = date(2026, 9, 10)
WIDE = timedelta(hours=6)
GRAINS = (AnalyticsHourlyRollup, AnalyticsDailyRollup, AnalyticsMonthlyRollup)
MODELS = (*GRAINS, AnalyticsRecordFact, AnalyticsFact, AnalyticsFactLedger, AnalyticsQualityIssue,
          AnalyticsPendingWindow, AnalyticsTenantState, AnalyticsMetric,
          AnalyticsTransactionRegistry, LogTransaction)
SIGN_IN = sign_in_place.SIGN_IN_METHOD
SOFT, ERROR = LogTransactionStatus.soft, LogTransactionStatus.error


# --- the definition, with no database ----------------------------------------------------------

def test_the_logins_seed_is_a_valid_definition_per_person_at_hour_and_day():
    assert d.validate(d.LOGINS) == []
    assert d.LOGINS.dimensions == ("user_name",)
    assert {"hourly", "daily"} <= set(d.LOGINS.grains)
    assert d.LOGINS.method_filter == (SIGN_IN,)
    assert d.LOGINS in d.SEEDS and d.CONSUMPTION in d.SEEDS


def test_a_login_is_a_sign_in_that_did_not_fail():
    rows = [{"method": SIGN_IN, "status": "soft"}, {"method": SIGN_IN, "status": "success"},
            {"method": SIGN_IN, "status": "error"}, {"method": "ConfirmPickLine", "status": "success"},
            {"method": "GetAccessToken", "status": "success"}]
    assert d.fold(rows, d.LOGINS)[logins.MEASURE][d.Role.count_value] == 2


# --- on rows -----------------------------------------------------------------------------------

async def _wipe():
    async with async_session() as db:
        for cc in (CC, OTHER):
            for model in MODELS:
                await db.execute(delete(model).where(model.customer_code == cc))
            await db.execute(delete(Job).where(Job.customer_code == cc))
            await db.execute(delete(Customer).where(Customer.customer_code == cc))
        await db.commit()


@pytest.fixture(autouse=True)
async def clean():
    await _wipe()
    async with async_session() as db:
        db.add_all([Customer(customer_code=cc, name="logins probe", timezone="Europe/London")
                    for cc in (CC, OTHER)])
        await db.commit()
    yield
    await _wipe()


async def _plant(*specs, cc: str = CC) -> list[uuid.UUID]:
    """`specs` are (minutes after T0, user, company, warehouse, status, method): one sealed call
    each, then the ticket that tells the worker the range changed."""
    async with async_session() as db:
        job = Job(customer_code=cc, filename="t.log", document_type="transaction_log",
                  storage_key=f"{cc}/{uuid.uuid4().hex}/t.log", status="completed")
        db.add(job)
        await db.flush()
        rows = []
        for minutes, user, company, warehouse, status, method in specs:
            at = T0 + timedelta(minutes=minutes)
            rows.append(LogTransaction(
                customer_code=cc, job_id=job.id, sealed=True, started_at=at, ended_at=at,
                date=at.date(), duration_ms=100, method=method, status=status, user_name=user,
                device_name="HH-1", company=company, warehouse=warehouse,
                place_source=sign_in_place.FROM_REPLY if method == SIGN_IN and company else None))
        db.add_all(rows)
        db.add(AnalyticsPendingWindow(customer_code=cc, range_start=T0 - WIDE,
                                      range_end=T0 + WIDE))
        await db.commit()
    return [r.id for r in rows]


#: Two people of company 701 at AAA, one at BBB, one of 702, one good sign-in with no place,
#: one failed sign-in, and one call that is not a sign-in.
MIXED = ((0, "UA", "701", "AAA", SOFT, SIGN_IN), (5, "UA", "701", "AAA", SOFT, SIGN_IN),
         (70, "UA", "701", "AAA", SOFT, SIGN_IN), (10, "UB", "701", "AAA", SOFT, SIGN_IN),
         (15, "UC", "701", "BBB", SOFT, SIGN_IN), (20, "UD", "702", "AAA", SOFT, SIGN_IN),
         (25, "UE", None, None, SOFT, SIGN_IN), (30, "UA", None, None, ERROR, SIGN_IN),
         (35, "UA", "701", "AAA", LogTransactionStatus.success, "ConfirmPickLine"))


async def _stored(model) -> dict[tuple, int]:
    """The stored logins at one grain: {(company, warehouse, user): count}."""
    async with async_session() as db:
        seed = await db.scalar(select(AnalyticsMetric.id).where(
            AnalyticsMetric.customer_code == CC, AnalyticsMetric.name == d.LOGINS.name))
        rows = (await db.execute(
            select(model.company, model.warehouse, model.dim1, func.sum(model.count_value))
            .where(model.customer_code == CC, model.definition_id == seed,
                   model.measure_name == logins.MEASURE)
            .group_by(model.company, model.warehouse, model.dim1))).all()
    return {(r[0], r[1], r[2]): int(r[3]) for r in rows}


async def test_every_data_space_gets_the_logins_metric_beside_consumption_once():
    async with async_session() as db:
        first = await registry.ensure_seed(db, CC)
        again = await registry.ensure_seed(db, CC)
        await db.commit()
        names = sorted((await db.execute(select(AnalyticsMetric.name).where(
            AnalyticsMetric.customer_code == CC))).scalars())
        consumption = await db.scalar(select(AnalyticsMetric.id).where(
            AnalyticsMetric.customer_code == CC, AnalyticsMetric.name == d.CONSUMPTION.name))
    assert names == ["consumption", "logins"]
    assert first == again == consumption


async def test_the_fold_gives_one_row_per_person_and_place_at_every_grain():
    await _plant(*MIXED)
    await n3.consume_tenant(CC)
    expected = {("701", "AAA", "UA"): 3, ("701", "AAA", "UB"): 1, ("701", "BBB", "UC"): 1,
                ("702", "AAA", "UD"): 1, (None, None, "UE"): 1}
    for model in GRAINS:
        assert await _stored(model) == expected, model.__tablename__


async def test_the_roll_up_equals_a_direct_count_of_the_calls_per_person_per_day():
    await _plant(*MIXED)
    await n3.consume_tenant(CC)
    async with async_session() as db:
        T = LogTransaction
        direct = {(r[0], r[1]): r[2] for r in (await db.execute(
            select(T.user_name, T.date, func.count()).where(
                T.customer_code == CC, T.method == SIGN_IN, T.status != ERROR)
            .group_by(T.user_name, T.date))).all()}
        rolled = await logins.by_person_and_day(db, CC, first=DAY, last=DAY)
    assert rolled == direct == {("UA", DAY): 3, ("UB", DAY): 1, ("UC", DAY): 1, ("UD", DAY): 1,
                                ("UE", DAY): 1}


async def test_a_company_scope_reads_its_own_logins_and_none_without_a_place():
    await _plant(*MIXED)
    await n3.consume_tenant(CC)
    async with scoped_data.open_session(async_session, DataScope(CC, all_sites=True, company="701")) as db:
        assert await logins.by_person_and_day(db, CC, first=DAY, last=DAY) == {
            ("UA", DAY): 3, ("UB", DAY): 1, ("UC", DAY): 1}
    async with scoped_data.open_session(async_session, DataScope(CC, site_ids=("BBB",), company="701")) as db:
        assert await logins.by_person_and_day(db, CC, first=DAY, last=DAY) == {("UC", DAY): 1}
    async with scoped_data.open_session(async_session, DataScope(CC, all_sites=True, company="702")) as db:
        assert await logins.by_person_and_day(db, CC, first=DAY, last=DAY) == {("UD", DAY): 1}


async def test_the_same_company_number_in_another_space_is_never_added_in():
    await _plant(*MIXED)
    await _plant((0, "UZ", "701", "AAA", SOFT, SIGN_IN), cc=OTHER)
    await n3.consume_tenant(CC)
    await n3.consume_tenant(OTHER)
    async with scoped_data.open_session(async_session, DataScope(OTHER, all_sites=True, company="701")) as db:
        assert await logins.by_person_and_day(db, OTHER, first=DAY, last=DAY) == {("UZ", DAY): 1}
        assert await logins.by_person_and_day(db, CC, first=DAY, last=DAY) == {}


async def test_a_data_space_whose_logins_were_never_folded_reads_as_nothing():
    # no metric row and no roll-up yet: the reader returns nothing, never a guess
    async with async_session() as db:
        assert await logins.by_person_and_day(db, CC, first=DAY, last=DAY) == {}


async def test_a_sign_in_that_loses_its_place_leaves_its_companys_roll_up():
    # UA signs in (reply says 701/AAA) and the very next call on the handheld says 702/AAA
    await _plant((0, "UA", "701", "AAA", SOFT, SIGN_IN),
                 (1, "UA", "702", "AAA", LogTransactionStatus.success, "ConfirmPickLine"),
                 (10, "UB", "701", "AAA", SOFT, SIGN_IN))
    await n3.consume_tenant(CC)
    assert (await _stored(AnalyticsDailyRollup))[("701", "AAA", "UA")] == 1
    async with async_session() as db:
        flagged = await sign_in_place.cross_check(db, CC, since=T0 - WIDE, until=T0 + WIDE)
        await db.commit()
    assert flagged == 1
    await n3.consume_tenant(CC)
    for model in GRAINS:
        assert await _stored(model) == {(None, None, "UA"): 1, ("701", "AAA", "UB"): 1}, model.__tablename__
