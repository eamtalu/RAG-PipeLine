"""Chunk 284 (v2 phase 2, stage 2d): the demand forecast is made per company, per site within it.

Until now a forecast was one per data space: it learned from every settled pick row of the space,
whatever its company, and its rows named no company. From this chunk a run is for one company.
It reads its history through that company's own scope, so it learns from that company's rows and
from no row that names another company or none; every row it writes carries the company; and a
person reads the forecast of the company their scope names. A site is a warehouse inside the
company, so the same warehouse code under two companies is two forecasts. No company number is
special: the fixtures use numbers on purpose different from the real ones.

Pinned here
-----------
    learn      a company's run learns from its own rows only; other rows change nothing in it
    keep       two companies of one space keep their own rows for the same subject and day
    score      each company is scored against its own actuals
    scope      a company session reads its company's runs, series, accuracy and predictions;
               a site reads its warehouse inside its company; a system caller reads as before
    which      enabled companies get a run each; a space with no company recorded keeps its one
               run without a company; a space with companies but none enabled gets none
    worker     the nightly loop is due per company
    backfill   forecast rows written before take the company only when every settled row of
               the space names that one company; otherwise they stay without one
"""
from datetime import date, datetime, timedelta, timezone

import pytest
from sqlalchemy import delete, func, select, update

from app.config.database import async_session
from app.persistence.models.analytics_forecast import (AnalyticsForecastAccuracy, AnalyticsForecastRun,
                                                       AnalyticsForecastSeries)
from app.persistence.models.analytics_ml import AnalyticsPrediction
from app.persistence.models.analytics_settlement import AnalyticsSettledRow
from app.persistence.models.tenant_company import NOT_CONFIGURED, TenantCompany
from app.services import scoped_data
from app.services.analytics_forecast import MODEL_VERSION, company_backfill, plan, run_store, runner
from app.services.scoped_data import DataScope
from app.services.workers import analytics_forecast_worker as worker
from tests import forecast_fixtures as fx
from tests.company_fixtures import enabled_company

CC, PLAIN = "test_c284_a", "test_c284_b"
FIRST = date(2026, 9, 7)   # a Monday
AS_OF = date(2026, 10, 4)  # the Sunday four weeks later
UTC = timezone.utc
CFG = plan.ForecastConfig(
    settlement=fx.SETTLEMENT, units_value="picked", history_days=120, min_history_days=14, min_days_ets=21,
    item_daily_min_active_days=10, max_items=200, backtest_folds=4, score_lag_hours=2,
    accuracy_window_days=28, staffing_buffer_pct=0.10)
TABLES = (AnalyticsPrediction, AnalyticsForecastSeries, AnalyticsForecastAccuracy, AnalyticsForecastRun)
#: The tables a first run fills; accuracy rows appear once a predicted day has been scored.
SCORED_LATER = (AnalyticsPrediction, AnalyticsForecastSeries, AnalyticsForecastRun)


@pytest.fixture(autouse=True)
async def clean():
    for cc in (CC, PLAIN):
        await fx.wipe(cc)
        await fx.seed_tenant(cc)
    yield
    for cc in (CC, PLAIN):
        await fx.wipe(cc)


def _day(cc: str, day: date, *, company: str | None, lines: int, warehouse: str = "AAA") -> list:
    at = datetime(day.year, day.month, day.day)
    return fx.shift_rows(cc, at, lines=lines, pickers=3, warehouse=warehouse, company=company)


async def _plant_mixed(days: int = 28, start: date = FIRST) -> None:
    """Company 701 picks 60 lines a day at AAA and 12 at BBB, company 702 picks 20 at AAA (the
    same warehouse code), and 6 lines a day name no company."""
    rows = []
    for i in range(days):
        day = start + timedelta(days=i)
        rows += _day(CC, day, company="701", lines=60) + _day(CC, day, company="701", lines=12, warehouse="BBB")
        rows += _day(CC, day, company="702", lines=20) + _day(CC, day, company=None, lines=6)
    await fx.plant(rows)


async def _run(company: str | None, cc: str = CC, as_of: date = AS_OF, now: datetime | None = None) -> dict:
    out = await runner.run_tenant(cc, as_of_date=as_of, trigger="manual", cfg=CFG, company=company, now=now)
    assert out["status"] == "completed", out
    return out


async def _values(company: str | None, *, subject_kind: str = "total", subject: str = "total", grain: str = "day",
                  metric: str = "lines", cc: str = CC) -> list[tuple[str, float]]:
    P = AnalyticsPrediction
    async with async_session() as db:
        rows = (await db.execute(select(P.horizon, P.value).where(
            P.customer_code == cc, P.company.is_not_distinct_from(company), P.metric == metric, P.grain == grain,
            P.subject_kind == subject_kind, P.subject == subject).order_by(P.target_at, P.horizon))).all()
    return [(h, float(v)) for h, v in rows]


# ==================================================== 1. what a company's run learns from

async def test_a_companys_run_learns_from_its_own_rows_and_two_companies_keep_their_own_forecasts():
    await _plant_mixed()
    await _run("701")
    await _run("702")
    big, small = await _values("701"), await _values("702")
    assert len(big) == len(small) == 14
    # 701 picks 72 lines a day over its two sites, 702 picks 20: neither is the space's 98
    assert all(60 <= v <= 85 for _h, v in big), big
    assert all(15 <= v <= 26 for _h, v in small), small
    # the same warehouse code under two companies is two forecasts
    assert all(50 <= v <= 70 for _h, v in await _values("701", subject_kind="warehouse", subject="AAA"))
    assert all(15 <= v <= 26 for _h, v in await _values("702", subject_kind="warehouse", subject="AAA"))
    assert await _values("702", subject_kind="warehouse", subject="BBB") == []
    # nothing was written without a company
    assert await _values(None) == []


#: (metric, subject kind, subject, grain): a headline, the hours, a site and an item of company 701
PROBES = (("lines", "total", "total", "day"), ("lines", "total", "total", "hour"),
          ("lines", "warehouse", "AAA", "week"), ("units", "item_number", "104568", "week"))


async def _probe() -> dict:
    return {key: await _values("701", metric=key[0], subject_kind=key[1], subject=key[2], grain=key[3])
            for key in PROBES}


async def test_rows_of_another_company_or_of_none_change_nothing_in_a_companys_forecast():
    await _plant_mixed()
    await _run("701")
    before = await _probe()
    async with async_session() as db:
        await db.execute(delete(AnalyticsSettledRow).where(
            AnalyticsSettledRow.customer_code == CC, AnalyticsSettledRow.company.is_distinct_from("701")))
        await db.commit()
    await _run("701")
    assert await _probe() == before and all(before.values())


async def test_each_company_is_scored_against_its_own_actuals():
    await _plant_mixed()
    made = datetime(2026, 10, 5, 3, 0, tzinfo=UTC)
    await _run("701", now=made)
    await _run("702", now=made)
    # Monday 5 Oct happens, and the next night's runs score it
    await fx.plant(_day(CC, AS_OF + timedelta(days=1), company="701", lines=60)
                   + _day(CC, AS_OF + timedelta(days=1), company="701", lines=12, warehouse="BBB")
                   + _day(CC, AS_OF + timedelta(days=1), company="702", lines=20))
    later = made + timedelta(days=2)
    await _run("701", as_of=AS_OF + timedelta(days=2), now=later)
    await _run("702", as_of=AS_OF + timedelta(days=2), now=later)
    P = AnalyticsPrediction
    async with async_session() as db:
        scored = dict((await db.execute(select(P.company, P.actual).where(
            P.customer_code == CC, P.metric == "lines", P.grain == "day", P.subject_kind == "total",
            P.horizon == "1d", P.target_at == datetime(2026, 10, 4, 23, 0, tzinfo=UTC)))).all())
        accuracy = {c for (c,) in (await db.execute(select(AnalyticsForecastAccuracy.company).where(
            AnalyticsForecastAccuracy.customer_code == CC).distinct())).all()}
    for company in ("701", "702"):
        seen = await _counts(DataScope(CC, all_sites=True, company=company))
        assert seen["analytics_forecast_accuracy"] == {company}
    lines_701 = float(scored["701"])
    assert 60 <= lines_701 <= 72 and 15 <= float(scored["702"]) <= 20  # the shift's small hours fall on the 6th
    assert accuracy == {"701", "702"}


# ==================================================== 2. who reads which forecast

async def _counts(scope: DataScope) -> dict[str, set]:
    """What a session of this scope reads from the four forecast tables: the companies it sees,
    and the warehouses among the prediction subjects."""
    async with scoped_data.open_session(async_session, scope) as db:
        seen = {m.__tablename__: {c for (c,) in (await db.execute(
            select(m.company).where(m.customer_code == CC).distinct())).all()} for m in TABLES}
        P = AnalyticsPrediction
        seen["kinds"] = {k for (k,) in (await db.execute(
            select(P.subject_kind).where(P.customer_code == CC).distinct())).all()}
        seen["warehouses"] = {s for (s,) in (await db.execute(
            select(P.subject).where(P.customer_code == CC, P.subject_kind == "warehouse").distinct())).all()}
    return seen


async def test_a_company_session_reads_its_own_companys_forecast_and_a_site_its_warehouse_inside_it():
    await _plant_mixed()
    await _run("701")
    await _run("702")
    whole = await _counts(DataScope(CC, all_sites=True, company="701"))
    assert all(whole[m.__tablename__] == {"701"} for m in SCORED_LATER), whole
    assert whole["warehouses"] == {"AAA", "BBB"} and "total" in whole["kinds"]
    other = await _counts(DataScope(CC, all_sites=True, company="702"))
    assert all(other[m.__tablename__] == {"702"} for m in SCORED_LATER) and other["warehouses"] == {"AAA"}
    site = await _counts(DataScope(CC, site_ids=("BBB",), company="701"))
    # its own warehouse's total, and since chunk 295 its own items and transaction types
    assert site["analytics_predictions"] == {"701"} and site["warehouses"] == {"BBB"}
    assert site["kinds"] == {"warehouse", "site_item_number", "site_transaction_name"}
    # a system caller (the web's service token) reads as before: every row of the space
    system = await _counts(DataScope.for_system(CC))
    assert system["analytics_predictions"] == {"701", "702"}


async def test_a_forecast_row_with_no_company_is_read_by_no_company_session():
    await fx.plant([r for i in range(28) for r in _day(CC, FIRST + timedelta(days=i), company=None, lines=40)])
    await _run(None)
    assert len(await _values(None)) == 14
    seen = await _counts(DataScope(CC, all_sites=True, company="701"))
    assert all(seen[m.__tablename__] == set() for m in TABLES)


# ==================================================== 3. which companies get a run

async def test_enabled_companies_get_a_run_each_and_a_space_with_none_enabled_gets_none():
    async with async_session() as db:
        # nothing recorded: the space keeps its one forecast without a company, as before
        assert await runner.forecast_companies(db, PLAIN) == [None]
        at = datetime(2026, 1, 1, tzinfo=UTC)
        db.add(TenantCompany(customer_code=CC, company="703", state=NOT_CONFIGURED, first_seen_at=at, last_seen_at=at))
        await db.commit()
        # companies are known but nobody enabled one: forecasting the space would blend them
        assert await runner.forecast_companies(db, CC) == []
        db.add_all([enabled_company(CC, "701"), enabled_company(CC, "702")])
        await db.commit()
        assert await runner.forecast_companies(db, CC) == ["701", "702"]


async def test_the_nightly_loop_is_due_per_company():
    async with async_session() as db:
        db.add_all([enabled_company(CC, "701"), enabled_company(CC, "702")])
        done = await run_store.create(db, CC, as_of_date=AS_OF, trigger="nightly", model_version=MODEL_VERSION,
                                      company="701")
        await db.commit()
        await run_store.claim(db, done.id)
        await run_store.finish(db, done.id, status="completed")
        await db.commit()
    now = datetime(2026, 10, 5, 2, 0, tzinfo=UTC)  # 03:00 in London
    due = [d for d in await worker.due_tenants(now, run_hour=3) if d[0] in (CC, PLAIN)]
    assert due == [(CC, AS_OF, "702"), (PLAIN, AS_OF, None)]


async def test_the_nightly_pass_makes_a_fresh_forecast_per_company_and_keeps_a_shared_warehouse_apart(monkeypatch):
    """The whole path on 28 days of made-up picks: the loop finds two enabled companies, runs
    each once, and warehouse AAA, which both use, gets one forecast under each company."""
    await _plant_mixed()
    async with async_session() as db:
        db.add_all([enabled_company(CC, "701"), enabled_company(CC, "702")])
        await db.commit()

    async def only_mine():
        return [CC]

    monkeypatch.setattr(worker, "_candidates", only_mine)
    monkeypatch.setattr(runner, "config_from_settings", lambda cc: CFG)
    night = datetime(2026, 10, 5, 2, 0, tzinfo=UTC)  # 03:00 in London, the morning after AS_OF
    assert await worker.forecast_once(night) == {"due": 2, "completed": 2, "skipped": 0, "failed": 0}
    # each company's total is its own: 72 lines a day for 701, 20 for 702, never the space's 98
    assert all(60 <= v <= 85 for _h, v in await _values("701"))
    assert all(15 <= v <= 26 for _h, v in await _values("702"))
    # the shared warehouse code: 60 lines a day under 701, 20 under 702, at every grain
    for grain, days in (("day", 1), ("week", 7)):
        big = await _values("701", subject_kind="warehouse", subject="AAA", grain=grain)
        small = await _values("702", subject_kind="warehouse", subject="AAA", grain=grain)
        assert big and len(big) == len(small)
        assert all(b > 2 * s for (_hb, b), (_hs, s) in zip(big, small)), (grain, big, small)
    # the hours of the shared warehouse are cut per company too, and add up to that company's day
    hours_701 = await _values("701", subject_kind="warehouse", subject="AAA", grain="hour")
    hours_702 = await _values("702", subject_kind="warehouse", subject="AAA", grain="hour")
    assert len(hours_701) == len(hours_702) == 8 * 24
    assert sum(v for _h, v in hours_701) > 2 * sum(v for _h, v in hours_702) > 0
    # nothing was forecast for the space as a whole, and nothing for the rows that name no company
    assert await _values(None) == [] and await _values(None, subject_kind="warehouse", subject="AAA") == []
    P = AnalyticsPrediction
    async with async_session() as db:
        companies = {c for (c,) in (await db.execute(select(P.company).where(P.customer_code == CC).distinct())).all()}
        runs = sorted((await db.execute(select(AnalyticsForecastRun.company, AnalyticsForecastRun.status).where(
            AnalyticsForecastRun.customer_code == CC))).all())
    assert companies == {"701", "702"} and runs == [("701", "completed"), ("702", "completed")]
    # the same night again: both are done, nothing is due
    assert (await worker.forecast_once(night))["due"] == 0


# ==================================================== 4. the rows written before

async def _untag() -> None:
    async with async_session() as db:
        for model in TABLES:
            await db.execute(update(model).where(model.customer_code == CC).values(company=None))
        await db.commit()


async def _tagged() -> dict[str, tuple[int, int]]:
    """Per forecast table: (rows with a company, rows without)."""
    out = {}
    async with async_session() as db:
        for model in TABLES:
            row = (await db.execute(select(func.count(model.company), func.count()).where(
                model.customer_code == CC))).one()
            out[model.__tablename__] = (row[0], row[1] - row[0])
    return out


async def test_old_forecast_rows_take_the_company_when_every_settled_row_names_that_one_company():
    await fx.plant([r for i in range(28) for r in _day(CC, FIRST + timedelta(days=i), company="701", lines=40)])
    await _run("701")
    await _untag()   # as the rows were before this chunk
    async with async_session() as db:
        assert await company_backfill.only_company(db, CC, fx.SETTLEMENT) == "701"
    report = await company_backfill.fill(async_session, CC, fx.SETTLEMENT, batch_days=30)
    assert report.company == "701" and report.reason == ""
    tagged = await _tagged()
    assert all(without == 0 for _with, without in tagged.values())
    assert all(tagged[m.__tablename__][0] > 0 for m in SCORED_LATER)
    assert report.predictions == tagged["analytics_predictions"][0] and report.runs == 1
    again = await company_backfill.fill(async_session, CC, fx.SETTLEMENT, batch_days=30)
    assert again.predictions == 0 and again.company == "701"


async def test_a_dry_run_counts_and_writes_nothing():
    await fx.plant([r for i in range(28) for r in _day(CC, FIRST + timedelta(days=i), company="701", lines=40)])
    await _run("701")
    await _untag()
    report = await company_backfill.fill(async_session, CC, fx.SETTLEMENT, dry_run=True)
    assert report.company == "701" and report.predictions > 0
    assert all(with_company == 0 for with_company, _without in (await _tagged()).values())


@pytest.mark.parametrize("extra", ["702", None])
async def test_old_forecast_rows_stay_without_a_company_when_the_history_is_not_one_companys(extra):
    await fx.plant([r for i in range(28) for r in _day(CC, FIRST + timedelta(days=i), company="701", lines=40)]
                   + _day(CC, FIRST, company=extra, lines=1))
    await _run(None)   # a forecast of the whole space, as before this chunk
    report = await company_backfill.fill(async_session, CC, fx.SETTLEMENT)
    assert report.company is None and report.predictions == 0 and "one company" in report.reason
    assert all(with_company == 0 for with_company, _without in (await _tagged()).values())


async def test_an_old_row_whose_tagged_twin_exists_gives_way_to_it():
    await fx.plant([r for i in range(28) for r in _day(CC, FIRST + timedelta(days=i), company="701", lines=40)])
    await _run("701")
    await _untag()
    await _run("701")   # the same night again after the deploy: the same keys, now with the company
    before = (await _tagged())["analytics_predictions"]
    assert before[0] == before[1] > 0
    await company_backfill.fill(async_session, CC, fx.SETTLEMENT, batch_days=30)
    after = await _tagged()
    assert after["analytics_predictions"] == (before[0], 0)
    assert after["analytics_forecast_series"][1] == 0 and after["analytics_forecast_accuracy"][1] == 0
