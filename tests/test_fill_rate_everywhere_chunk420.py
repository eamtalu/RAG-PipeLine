"""Chunk 420: every page reads the one fill-rate figure (owner, 22 and 23 Dec 2026).

Home, the all-sites view, the site checks, Releases and the watches used to work out fill rate
themselves, on units, letting an over-pick cover a shortage. They now read the fill-rate builder
(chunk 419): each pick line's share filled, averaged, and quantities per unit kind.

Brighton orders 10 milk and 10 bread and 1 KG of cheese, and picks 12 milk, 8 bread and 0.5 KG:
milk 100%, bread 80%, cheese 50%, so the fill rate is 76.7%. The old netted figure was 97.6%
((21 - 0.5) / 21), because the extra milk covered the missing bread and the kilograms were added
to the eaches.
"""

from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from app.api.v1 import analytics as api
from app.config.database import async_session
from app.persistence.models.analytics_lookup import AnalyticsLookupValue
from app.services.report_builders import fill_rate
from app.services.teams.sites import Site
from tests.golden.plant import BODY, T0, fact, register_analytics_tenant, wipe_analytics

CC = "fillrate420"
SETTLEMENT = {**BODY, "carry": [*BODY["carry"], "warehouse"]}
BEGINNING = datetime(2000, 1, 1, tzinfo=timezone.utc)
BRIGHTON = Site("BRI", "Brighton")
LINES = [("MILK", 10, 12, "EA"), ("BREAD", 10, 8, "EA")]
EXPECTED_FILL = (1 + 0.8 + 0.5) / 3


@pytest.fixture
async def planted():
    await wipe_analytics(CC)
    await register_analytics_tenant(CC)
    async with async_session() as db:
        for at, (rep, expected, picked, _unit) in enumerate(LINES):
            db.add(fact(CC, at, expected, picked, rep=rep, item=f"item-{rep}"))
        cheese = fact(CC, 2, 1, 1, rep="CHEESE", item="item-CHEESE")
        cheese.attributes = {**cheese.attributes, "ExpectedQuantity": "1",
                             "QuantityPicked": "0.5"}
        db.add(cheese)
        for rep, unit in (("MILK", "EA"), ("BREAD", "EA"), ("CHEESE", "KG")):
            db.add(AnalyticsLookupValue(
                customer_code=CC, company=None, lookup="item description", key=f"item-{rep}",
                attribute="basic_uom", value=unit, valid_from=BEGINNING,
                first_seen_at=BEGINNING, last_seen_at=BEGINNING))
        await db.commit()
        await api.create_settlement(body=SETTLEMENT, backfill=True, customer=CC, db=db)
    yield
    await wipe_analytics(CC)


WINDOW = (T0 - timedelta(hours=1), T0 + timedelta(hours=1))


async def test_the_builder_reads_the_owners_example(planted):
    async with async_session() as db:
        report = await fill_rate.read_in(db, CC, start=WINDOW[0], end=WINDOW[1], site_id="BRI")
    assert report.fill_rate == pytest.approx(EXPECTED_FILL)
    assert report.units_short == {"EA": Decimal(2), "KG": Decimal("0.5")}


async def test_home_and_the_site_checks_show_the_builders_fill_rate(planted):
    from app.services.teams import exec_home

    async with async_session() as db:
        metrics = await exec_home.window_metrics(db, CC, BRIGHTON, *WINDOW, with_pickers=False)
        daily = await exec_home.daily_fill_rates(db, CC, BRIGHTON, *WINDOW)
    assert metrics["fill_rate"] == pytest.approx(EXPECTED_FILL)
    assert list(daily.values()) == [pytest.approx(EXPECTED_FILL)]


async def test_the_all_sites_weeks_show_the_builders_fill_rate(planted):
    from app.services.teams import all_sites

    async with async_session() as db:
        weekly = await all_sites._weekly(db, CC, BRIGHTON, *WINDOW)
    assert list(weekly.values()) == [pytest.approx(EXPECTED_FILL)]


async def test_the_home_snapshot_and_the_watches_show_the_builders_fill_rate(planted,
                                                                            monkeypatch):
    from app.services.teams import home_snapshot

    monkeypatch.setattr(home_snapshot, "datetime", _Frozen)
    async with async_session() as db:
        snapshot = await home_snapshot.compute(db, CC, BRIGHTON)
    tile = next(kpi for kpi in snapshot["kpis"] if kpi["id"] == "fill_rate")
    assert tile["value"] == home_snapshot._pct(Decimal(str(EXPECTED_FILL)))


class _Frozen(datetime):
    @classmethod
    def now(cls, tz=None):
        return T0 + timedelta(minutes=30)


def test_releases_weigh_lines_and_list_shortages_per_unit():
    from app.services.teams import releases_stats as rs

    rows = [rs.to_release({"key": [rep], "event_time": T0.isoformat(),
                           "attributes": {"expected": str(expected), "picked": str(picked)},
                           "looked_up": {"item description.basic_uom": unit,
                                         "delivery.customer_name": "Hotel Grand"}})
            for rep, expected, picked, unit in [*LINES, ("CHEESE", 1, 0.5, "KG")]]
    assert rs.fill_rate(rows) == pytest.approx(EXPECTED_FILL)
    assert rs.units_short(rows) == {"EA": 2, "KG": 0.5}
    customer = rs.customer_volume(rows)[0]
    assert customer["unitsShort"] == {"EA": 2, "KG": 0.5}
    assert customer["fillRate"] == pytest.approx(EXPECTED_FILL)
