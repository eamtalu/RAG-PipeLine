"""Chunk 422 part 2: the Deliveries page band and Home's on-time figure read the delivery
performance builder (owner, 22 and 23 Dec 2026: Q3 a, a band on the Deliveries page; Q1 c, both
on time and went, unknown counted beside them).
"""

from datetime import datetime, timedelta

import pytest

from app.config.database import async_session
from app.persistence.models.analytics_at_risk import AnalyticsAtRiskSettings
from app.services.teams import deliveries_page, exec_home
from app.services.teams.sites import Site
from tests import at_risk_fixtures as fx
from tests.test_delivery_performance_chunk422 import CC, DAY, _delivery, _sites

BRIGHTON = Site("BRI", "Brighton")
#: the page's clock: the afternoon of the planted day, in the customer's zone
NOW = fx.local_day(DAY, 15, 0)


@pytest.fixture
async def week():
    await fx.wipe(CC)
    await fx.seed_tenant(CC)      # the settlements Home reads
    await _sites("BRI", "LON")
    await fx.plant([
        _delivery("f1", "BRI01", minutes_after_usual=-20),               # fine
        _delivery("f2", "BRI04", minutes_after_usual=-5),                # fine
        _delivery("h1", "BRI01", minutes_after_usual=90),                # held past the hour
        _delivery("m1", "BRI01", outcome="never_loaded"),                # missed
        _delivery("u1", "BRI04", outcome="unknown"),                     # unknown
        _delivery("l1", "LON02", minutes_after_usual=-30, warehouse="LON"),
    ])
    yield
    await fx.wipe(CC)


async def test_the_deliveries_page_carries_on_time_and_went_for_each_window(week):
    async with async_session() as db:
        row = await deliveries_page.compute(db, CC, BRIGHTON, now=NOW)
    today = row["performance"]["today"]
    assert (today["fine"], today["held"], today["missed"], today["unknown"]) == (2, 1, 1, 1)
    assert today["on_time_rate"] == pytest.approx(0.5) and today["went_rate"] == pytest.approx(0.75)
    # the route that most needs a look: BRI01 had one held and one missed
    assert today["worst_route"] == {"route": "BRI01", "warehouse": "BRI",
                                    "held": 1, "missed": 1}
    assert row["performance"]["week"]["judged"] == 4
    # yesterday had no closed delivery: no figure, never 100%
    yesterday = row["performance"]["yesterday"]
    assert yesterday["on_time_rate"] is None and yesterday["judged"] == 0
    assert yesterday["worst_route"] is None


async def test_a_route_with_nothing_late_is_not_named_worst(week):
    async with async_session() as db:
        row = await deliveries_page.compute(db, CC, Site("LON", "London"), now=NOW)
    assert row["performance"]["today"]["on_time_rate"] == pytest.approx(1.0)
    assert row["performance"]["today"]["worst_route"] is None


async def test_home_on_time_uses_the_sites_held_allowance(week):
    start = fx.local_day(DAY, 0, 0)
    async with async_session() as db:
        before = await exec_home.window_metrics(db, CC, BRIGHTON, start, NOW, with_pickers=False)
        db.add(AnalyticsAtRiskSettings(customer_code=CC, held_after_min=120))
        await db.commit()
        after = await exec_home.window_metrics(db, CC, BRIGHTON, start, NOW, with_pickers=False)
    # the 90-minute late delivery is held under the default hour and fine under two hours
    assert before["on_time"] == pytest.approx(0.5) and before["departures"] == 4
    assert after["on_time"] == pytest.approx(0.75) and after["left_behind"] == 1


async def test_a_window_ending_at_midnight_does_not_take_the_next_day(week):
    # the seven days before the planted day end at its midnight and hold none of its deliveries
    end = fx.local_day(DAY, 0, 0)
    async with async_session() as db:
        metrics = await exec_home.window_metrics(db, CC, BRIGHTON, end - timedelta(days=7), end,
                                                 with_pickers=False)
    assert metrics["on_time"] is None and metrics["departures"] == 0
