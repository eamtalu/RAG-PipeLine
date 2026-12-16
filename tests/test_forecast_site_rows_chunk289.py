"""Chunk 289 (v2 phase 2, stage 2e): a site's forecast rows hold that site's forecast only.

The Forecast page of a site showed the site's own series, and beside it five panels read for the
whole company: accuracy, pickers by hour, the heat map, the items and the transactions. So a
person limited to one site saw company-wide forecast sections. From this chunk a site's rows are
built inside the site's own data scope: accuracy, pickers by hour and the heat map are the
site's own (the forecast keeps them per warehouse), and the items and the transactions, which
exist only for the whole company, are left out and named in `withheld_panels`. The whole
company's row is as before. The Overview card of a site follows the same rule.

Pinned here
-----------
    site      a site row's accuracy, pickers and heat map are the site's; no items, no transactions
    company   the whole company's row keeps every panel
    scope     the sweeps build a site's rows in a session limited to that site
    card      the Overview forecast card of a site reads the site's own model and accuracy
"""
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from app.config.database import async_session
from app.persistence.repositories.site_repository import SiteRepository
from app.services import scoped_data
from app.services.analytics_forecast import plan, runner
from app.services.scoped_data import DataScope
from app.services.teams import forecast_detail, home_forecast, home_snapshot
from app.services.teams.mirror import InMemoryMirrorWriter
from app.services.teams.sites import Site
from tests import forecast_fixtures as fx
from tests.company_fixtures import enabled_company

CC = "test_c289"
FIRST = date(2026, 9, 7)
AS_OF = date(2026, 10, 4)
UTC = timezone.utc
TZ = ZoneInfo("Europe/London")
NOW = datetime(2026, 10, 5, 9, 0, tzinfo=UTC)
MADE = datetime(2026, 10, 5, 3, 0, tzinfo=UTC)
CFG = plan.ForecastConfig(
    settlement=fx.SETTLEMENT, units_value="picked", history_days=120, min_history_days=14, min_days_ets=21,
    item_daily_min_active_days=10, max_items=200, backtest_folds=4, score_lag_hours=2,
    accuracy_window_days=28, staffing_buffer_pct=0.10)
SMALL = Site("BBB", "Beta")
COMPANY = DataScope(CC, all_sites=True, company="701")
SITE = DataScope(CC, site_ids=("BBB",), company="701")


@pytest.fixture(autouse=True)
async def forecast(monkeypatch):
    """Company 701: 60 lines a day at AAA and 12 at BBB for four weeks, forecast as of 4 Oct, then
    one more day picked and a second run, so the first run's predictions are scored."""
    await fx.wipe(CC)
    await fx.seed_tenant(CC)
    monkeypatch.setattr(runner, "config_from_settings", lambda cc: CFG)

    def day(d: date) -> list:
        at = datetime(d.year, d.month, d.day)
        return (fx.shift_rows(CC, at, lines=60, pickers=6, warehouse="AAA", company="701")
                + fx.shift_rows(CC, at, lines=12, pickers=2, warehouse="BBB", company="701",
                                tx="JIT and Shorts Pick (Brighton)"))

    await fx.plant([r for i in range(29) for r in day(FIRST + timedelta(days=i))])
    async with async_session() as db:
        db.add(enabled_company(CC, "701"))
        await SiteRepository(db).upsert(CC, "AAA", "Alpha", sort_order=1)
        await SiteRepository(db).upsert(CC, "BBB", "Beta", sort_order=2)
        await db.commit()
    for as_of, now in ((AS_OF - timedelta(days=1), MADE - timedelta(days=1)), (AS_OF, MADE + timedelta(days=1))):
        out = await runner.run_tenant(CC, as_of_date=as_of, trigger="manual", cfg=CFG, company="701", now=now)
        assert out["status"] == "completed", out
    yield
    async with async_session() as db:
        from sqlalchemy import delete
        from app.persistence.models.tenant_site import TenantSite
        await db.execute(delete(TenantSite).where(TenantSite.customer_code == CC))
        await db.commit()
    await fx.wipe(CC)


def _day_lines(row: dict) -> float:
    """The first heat map day's forecast lines, summed over its hours."""
    return sum(float(h["lines_p50"] or 0) for h in row["heatmap"]["days"][0]["hours"])


async def test_a_site_row_holds_the_sites_own_panels_and_leaves_the_company_wide_ones_out():
    async with scoped_data.open_session(async_session, SITE) as db:
        row = await forecast_detail.compute(db, CC, SMALL, now=NOW)
    assert row["available"] and row["site_id"] == "BBB"
    # the heat map is BBB's twelve lines a day, not the company's seventy-two
    assert 6 <= _day_lines(row) <= 20
    # the pickers by hour are read for the warehouse (the page's clock is today's, so the points
    # of this October fixture may be empty; none may be the company's six pickers)
    assert max((p.get("p50") or 0 for p in row["hourly_pickers"]), default=0) <= 3
    assert row["accuracy"]["subject_kind"] == "warehouse" and row["accuracy"]["subject"] == "BBB"
    # since chunk 295 the site's own items and transaction types are on its row; the company's
    # are still not (BBB picks two items here, the company's list would be the same two at 72 a day)
    assert row["items"] and row["by_transaction"]["lines"]
    assert row["withheld_panels"] == [] and row["all_sites_panels"] == []


async def test_the_whole_companys_row_keeps_every_panel():
    async with scoped_data.open_session(async_session, COMPANY) as db:
        row = await forecast_detail.compute(db, CC, None, now=NOW)
    assert 55 <= _day_lines(row) <= 90
    assert row["items"] and row["by_transaction"]["lines"]
    assert row["accuracy"]["subject_kind"] == "total" and row["withheld_panels"] == []


@pytest.mark.parametrize("module", [forecast_detail, home_snapshot], ids=["forecast", "home"])
async def test_the_sweep_builds_a_sites_rows_in_a_session_limited_to_that_site(module, monkeypatch):
    seen = {}

    async def compute(db, code, site=None, **kwargs):
        seen[site.site_id if site else "all"] = (scoped_data.company_of(db), scoped_data.is_site_limited(db))
        return {"site_id": site.site_id if site else "all", "as_of": "2026-10-05T09:00:00+00:00", "site": "x"}

    monkeypatch.setattr(module, "compute", compute)

    class Writer:
        async def put(self, code, snapshot):
            pass

    if module is home_snapshot:
        await module.sweep_once(Writer(), only=[CC], mirror=InMemoryMirrorWriter())
    else:
        await module.sweep_once(InMemoryMirrorWriter(), only=[CC])
    assert seen == {"all": ("701", False), "AAA": ("701", True), "BBB": ("701", True)}


async def test_site_targets_get_a_site_session():
    async with async_session() as db:
        from app.services.teams.sites import company_reader
        async with company_reader(db, CC, site=SMALL) as reader:
            assert (scoped_data.company_of(reader), scoped_data.is_site_limited(reader)) == ("701", True)
        async with company_reader(db, CC) as reader:
            assert (scoped_data.company_of(reader), scoped_data.is_site_limited(reader)) == ("701", False)


async def test_the_overview_card_of_a_site_reads_the_sites_own_model_and_accuracy():
    async with scoped_data.open_session(async_session, SITE) as db:
        card = await home_forecast.compute(db, CC, NOW, TZ, SMALL)
    assert card["available"] and card["model"] not in (None, "–")
    assert "checked against 0 real days" not in card["note"]
    # tomorrow's forecast on the card is BBB's twelve lines, not the company's seventy-two
    ahead = [d for d in card["days"] if d.get("p50") is not None and d.get("actual") is None]
    assert ahead and all(d["p50"] <= 25 for d in ahead)
