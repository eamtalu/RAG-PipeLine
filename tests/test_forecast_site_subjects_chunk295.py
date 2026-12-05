"""Chunk 295: the forecast is also made per company, site and item or transaction type.

Since chunk 284 a company gets a forecast for its total, each warehouse, each transaction type and
each item. The last two existed for the whole company only, so a site's Forecast page could not
show them (chunk 289 left them out). From this chunk the run makes the same two families once per
warehouse that has enough history of its own, learning from that warehouse's rows only. A site
row carries its warehouse in a column of its own and a kind of its own (`site_item_number`,
`site_transaction_name`), so every existing read of the company-wide kinds is untouched. Made-up
company numbers on purpose.

Pinned here
-----------
    database  the three unique keys hold the warehouse
    run       a site's item and transaction forecasts learn from that site's rows only; two
              companies that share a warehouse code and an item keep four separate forecasts;
              the company-wide forecasts are what they were
    history   a site with too few days of its own gets no site forecast, and the run says so
    scope     a site session reads its own site's item and transaction rows, never another
              site's and never the company-wide ones; a company session reads them all
    scoring   a site row is scored against its own site's actuals
    page      a site's Forecast row holds its own items and transaction series; a site without
              enough history names the two panels and the reason
    web       the item list and the series read take a warehouse
"""
from datetime import date, datetime, timedelta, timezone

from sqlalchemy import select, text

from app.api.v1 import analytics_forecast as forecast_api
from app.config.database import async_session
from app.persistence.models.analytics_forecast import AnalyticsForecastAccuracy, AnalyticsForecastSeries
from app.persistence.models.analytics_ml import AnalyticsPrediction
from app.services import scoped_data
from app.services.analytics_forecast import plan
from app.services.scoped_data import DataScope
from app.services.teams import forecast_detail
from app.services.teams.sites import Site
from tests import forecast_fixtures as fx
from tests.company_fixtures import enabled_company
from tests.test_forecast_company_chunk284 import AS_OF, CC, FIRST, _run, clean  # noqa: F401

UTC = timezone.utc
SITE_ITEM, SITE_TX = plan.SITE_ITEM, plan.SITE_TRANSACTION


def _day(day: date, *, company: str, warehouse: str, lines: int, items: tuple[str, ...], tx: str) -> list:
    at = datetime(day.year, day.month, day.day)
    return fx.shift_rows(CC, at, lines=lines, pickers=3, warehouse=warehouse, company=company, items=items, tx=tx)


async def _plant_sites(days: int = 28, *, bbb_days: int | None = None) -> None:
    """Company 701 picks 60 lines a day at AAA (items I-1 and I-2, "Stock Pick") and 12 a day at
    BBB (items I-2 and I-3, "Milk Pick"); company 702 picks 20 a day at AAA (item I-1)."""
    rows = []
    for i in range(days):
        day = FIRST + timedelta(days=i)
        rows += _day(day, company="701", warehouse="AAA", lines=60, items=("I-1", "I-2"), tx="Stock Pick")
        if bbb_days is None or i >= days - bbb_days:
            rows += _day(day, company="701", warehouse="BBB", lines=12, items=("I-2", "I-3"), tx="Milk Pick")
        rows += _day(day, company="702", warehouse="AAA", lines=20, items=("I-1",), tx="Stock Pick")
    await fx.plant(rows)


async def _mean(company: str, kind: str, subject: str, *, warehouse: str | None = None,
                metric: str = "units", grain: str = "day") -> float | None:
    """The mean daily forecast of one series, or None when it has no prediction."""
    P = AnalyticsPrediction
    async with async_session() as db:
        values = (await db.execute(select(P.value).where(
            P.customer_code == CC, P.company == company, P.warehouse.is_not_distinct_from(warehouse),
            P.metric == metric, P.grain == grain, P.subject_kind == kind, P.subject == subject))).scalars().all()
    return sum(float(v) for v in values) / len(values) if values else None


# ==================================================== 1. the database


async def test_the_three_unique_keys_hold_the_warehouse(db):
    for name, tail in (("uq_analytics_predictions_key", "horizon, model_version, target_at)"),
                       ("uq_analytics_forecast_series_key", "subject_kind, subject)"),
                       ("uq_analytics_forecast_accuracy_key", "horizon, model_version)")):
        definition = await db.scalar(text("select pg_get_constraintdef(oid) from pg_constraint where conname = :n"),
                                     {"n": name})
        assert definition.startswith("UNIQUE NULLS NOT DISTINCT (customer_code, company, warehouse, metric,"), definition
        assert definition.endswith(tail), definition


# ==================================================== 2. the run


async def test_a_sites_item_and_transaction_forecasts_learn_from_that_sites_rows_only():
    await _plant_sites()
    await _run("701")
    await _run("702")
    # one pick line is 3 units; item I-2 moves at both sites of 701: 30 lines a day at AAA, 6 at BBB
    aaa, bbb = await _mean("701", SITE_ITEM, "I-2", warehouse="AAA"), await _mean("701", SITE_ITEM, "I-2", warehouse="BBB")
    whole = await _mean("701", "item_number", "I-2")
    assert 75 <= aaa <= 105 and 12 <= bbb <= 24, (aaa, bbb)
    assert abs((aaa + bbb) - whole) <= 0.15 * whole, (aaa, bbb, whole)
    # an item a site never picks has no forecast there
    assert await _mean("701", SITE_ITEM, "I-3", warehouse="AAA") is None
    assert await _mean("701", SITE_ITEM, "I-1", warehouse="BBB") is None
    # the transaction types of each site are its own
    assert 50 <= await _mean("701", SITE_TX, "Stock Pick", warehouse="AAA", metric="lines") <= 70
    assert 9 <= await _mean("701", SITE_TX, "Milk Pick", warehouse="BBB", metric="lines") <= 15
    assert await _mean("701", SITE_TX, "Milk Pick", warehouse="AAA", metric="lines") is None


async def test_two_companies_sharing_a_warehouse_code_and_an_item_keep_four_forecasts():
    await _plant_sites()
    await _run("701")
    await _run("702")
    # item I-1 at warehouse code AAA: 30 lines a day for 701, 20 for 702
    ours, theirs = await _mean("701", SITE_ITEM, "I-1", warehouse="AAA"), await _mean("702", SITE_ITEM, "I-1", warehouse="AAA")
    assert 75 <= ours <= 105 and 50 <= theirs <= 70, (ours, theirs)
    assert 75 <= await _mean("701", "item_number", "I-1") <= 105
    assert 50 <= await _mean("702", "item_number", "I-1") <= 70


async def test_the_company_wide_rows_carry_no_warehouse_and_are_what_they_were():
    await _plant_sites()
    await _run("701")
    P = AnalyticsPrediction
    async with async_session() as db:
        kinds = {(k, w is not None) for k, w in (await db.execute(select(P.subject_kind, P.warehouse).where(
            P.customer_code == CC).distinct())).all()}
    assert kinds == {("total", False), ("warehouse", False), ("transaction_name", False), ("item_number", False),
                     (SITE_ITEM, True), (SITE_TX, True)}
    # the company's lines a day: 60 at AAA and 12 at BBB
    assert 62 <= await _mean("701", "total", "total", metric="lines") <= 82


async def test_a_site_with_too_few_days_of_its_own_gets_no_site_forecast_and_the_run_says_so():
    await _plant_sites(bbb_days=6)  # BBB started six days ago; the company has 28
    out = await _run("701")
    assert await _mean("701", SITE_ITEM, "I-2", warehouse="AAA") is not None
    assert await _mean("701", SITE_ITEM, "I-2", warehouse="BBB") is None
    assert await _mean("701", SITE_TX, "Milk Pick", warehouse="BBB", metric="lines") is None
    async with async_session() as db:
        detail = await db.scalar(text("select detail from analytics_forecast_runs where id = :id"),
                                 {"id": out["run_id"]})
    assert detail["history"]["sites_without_history"] == {"BBB": 6}


# ==================================================== 3. who reads which rows


async def _seen(scope: DataScope) -> set[tuple[str, str | None]]:
    P = AnalyticsPrediction
    async with scoped_data.open_session(async_session, scope) as db:
        return {(k, w) for k, w in (await db.execute(
            select(P.subject_kind, P.warehouse).where(P.customer_code == CC).distinct())).all()}


async def test_a_site_session_reads_its_own_sites_item_and_transaction_rows_only():
    await _plant_sites()
    await _run("701")
    await _run("702")
    site = await _seen(DataScope(CC, site_ids=("BBB",), company="701"))
    assert site == {("warehouse", None), (SITE_ITEM, "BBB"), (SITE_TX, "BBB")}
    whole = await _seen(DataScope(CC, all_sites=True, company="701"))
    assert {(SITE_ITEM, "AAA"), (SITE_ITEM, "BBB"), ("item_number", None), ("total", None)} <= whole
    # the series and accuracy tables follow the same rule
    async with scoped_data.open_session(async_session, DataScope(CC, site_ids=("BBB",), company="701")) as db:
        S = AnalyticsForecastSeries
        series = {(k, w) for k, w in (await db.execute(
            select(S.subject_kind, S.warehouse).where(S.customer_code == CC).distinct())).all()}
    assert series == {("warehouse", None), (SITE_ITEM, "BBB"), (SITE_TX, "BBB")}


# ==================================================== 4. scoring


async def test_a_site_row_is_scored_against_its_own_sites_actuals():
    await _plant_sites(days=35)
    first = AS_OF  # four weeks in
    await _run("701", as_of=first, now=datetime(first.year, first.month, first.day, 23, tzinfo=UTC))
    later = first + timedelta(days=6)
    await _run("701", as_of=later, now=datetime(later.year, later.month, later.day, 23, tzinfo=UTC) + timedelta(days=1))
    P, A = AnalyticsPrediction, AnalyticsForecastAccuracy
    async with async_session() as db:
        scored = {w: float(a) for w, a in (await db.execute(
            select(P.warehouse, P.actual).where(
                P.customer_code == CC, P.subject_kind == SITE_TX, P.metric == "lines", P.grain == "day",
                P.horizon == "1d", P.scored_at.isnot(None)).order_by(P.target_at.desc()))).all()}
        accuracy = {w for (w,) in (await db.execute(select(A.warehouse).where(
            A.customer_code == CC, A.subject_kind == SITE_TX).distinct())).all()}
    assert 50 <= scored["AAA"] <= 62 and 9 <= scored["BBB"] <= 13, scored
    assert accuracy == {"AAA", "BBB"}


# ==================================================== 5. the page and the web


async def _site_row(site: Site) -> dict:
    now = datetime(AS_OF.year, AS_OF.month, AS_OF.day, 23, tzinfo=UTC)
    async with async_session() as plain:
        plain.add(enabled_company(CC, "701"))
        await plain.commit()
    async with scoped_data.open_session(async_session, DataScope(CC, site_ids=(site.site_id,), company="701")) as db:
        return await forecast_detail.compute(db, CC, site, now=now)


async def test_a_sites_forecast_row_holds_its_own_items_and_transaction_series():
    await _plant_sites()
    await _run("701")
    row = await _site_row(Site("BBB", "Beta"))
    assert row["withheld_panels"] == [] and row["withheld_reason"] is None
    assert sorted(i["item_number"] for i in row["items"]) == ["I-2", "I-3"]
    assert [s["key"] for s in row["by_transaction"]["lines"]] == ["Milk Pick"]


async def test_a_site_without_enough_history_names_the_two_panels_and_the_reason():
    await _plant_sites(bbb_days=6)
    await _run("701")
    row = await _site_row(Site("BBB", "Beta"))
    assert row["withheld_panels"] == ["by_transaction", "items"]
    assert row["withheld_reason"] == "This site has 6 days of picking so far; a forecast by item and by " \
                                     "transaction needs 14."
    assert row["items"] == [] and row["by_transaction"] == {"lines": [], "units": []}


async def test_a_site_whose_last_run_was_made_before_site_forecasts_says_the_next_run_makes_them():
    # the first hours after the rollout: the last run knew nothing of site forecasts
    await _plant_sites()
    out = await _run("701")
    async with async_session() as db:
        await db.execute(text("delete from analytics_predictions where customer_code = :c and warehouse is not null"), {"c": CC})
        await db.execute(text("delete from analytics_forecast_series where customer_code = :c and warehouse is not null"), {"c": CC})
        await db.execute(text("update analytics_forecast_runs set detail = detail #- '{history,sites_without_history}' "
                              "where id = :id"), {"id": out["run_id"]})
        await db.commit()
    row = await _site_row(Site("BBB", "Beta"))
    assert row["withheld_panels"] == ["by_transaction", "items"]
    assert row["withheld_reason"] == "This site's forecast by item and by transaction is made by the next nightly run."


async def test_the_web_item_list_and_series_take_a_warehouse(monkeypatch):
    monkeypatch.setattr(forecast_api, "_now", lambda: datetime(AS_OF.year, AS_OF.month, AS_OF.day, 23, tzinfo=UTC))
    await _plant_sites()
    await _run("701")
    async with scoped_data.open_session(async_session, DataScope(CC, all_sites=True, company="701")) as db:
        site_items = await forecast_api.list_items(metric="units", horizon="1w", sort="volume", limit=50, after=None,
                                                   q=None, warehouse="BBB", customer=CC, db=db)
        all_items = await forecast_api.list_items(metric="units", horizon="1w", sort="volume", limit=50, after=None,
                                                  q=None, warehouse=None, customer=CC, db=db)
        types = await forecast_api.list_subjects(subject_kind="transaction_name", metric="lines", limit=100,
                                                 warehouse="BBB", customer=CC, db=db)
        series = await forecast_api.read_series(metric="units", subject_kind="item_number", subject="I-2",
                                                grains="day", days_back=7, weeks_back=1, months_back=1, hours_back=24,
                                                horizon="latest", warehouse="BBB", customer=CC, db=db)
    assert sorted(i["item_number"] for i in site_items["items"]) == ["I-2", "I-3"]
    assert sorted(i["item_number"] for i in all_items["items"]) == ["I-1", "I-2", "I-3"]
    assert [s["subject"] for s in types["subjects"]] == ["Milk Pick"]
    ahead = [float(p["p50"]) for p in series["grains"]["day"]["points"] if p.get("p50") is not None]
    assert ahead and all(10 <= v <= 26 for v in ahead), ahead  # BBB's 6 lines of I-2 a day, 3 units each
