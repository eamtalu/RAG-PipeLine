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


# ---- review 1 of part 2 ----

async def test_p1_the_three_windows_come_from_one_snapshot(week, monkeypatch):
    from app.services.report_builders import delivery_performance as dp

    opened = []
    real = dp.snapshot_like

    def counting(db):
        opened.append(db)
        return real(db)

    monkeypatch.setattr(dp, "snapshot_like", counting)
    async with async_session() as db:
        row = await deliveries_page.compute(db, CC, BRIGHTON, now=NOW)
    assert len(opened) == 1
    # today is part of the week, so the week never has fewer judged deliveries
    assert row["performance"]["today"]["judged"] == row["performance"]["week"]["judged"] == 4


async def test_p1_two_rolling_weeks_never_count_the_boundary_day_twice(week):
    # the planted day is the boundary: a week ending at its 15:00 and the week starting then
    boundary = NOW
    async with async_session() as db:
        cur = await exec_home.window_metrics(db, CC, BRIGHTON, boundary, boundary + timedelta(days=7),
                                             with_pickers=False)
        prev = await exec_home.window_metrics(db, CC, BRIGHTON, boundary - timedelta(days=7), boundary,
                                              with_pickers=False)
    assert cur["departures"] + prev["departures"] == 4
    assert prev["departures"] == 4 and cur["departures"] == 0


def test_p1_all_sites_writes_a_near_perfect_on_time_as_more_than_99_9():
    from app.services.teams import all_sites

    week = {"fill_rate": None, "fill_rate_prev": None, "on_time": 1999 / 2000, "on_time_prev": 0.9,
            "left_behind": 1, "departures": 2000, "lines": 0, "lines_prev": 0, "pickers": 0,
            "pickers_prev": 0}
    titles = [line["title"] for _d, line in all_sites._site_lines("Brighton", week, [], 0.98)]
    assert any(">99.9%" in title for title in titles) and not any("100.0%" in t for t in titles)


# ---- review 2 of part 2 ----

async def test_p2_a_rolling_week_holds_a_departure_after_its_start_on_the_boundary_day(week):
    # split at 11:00 on the planted day: the 11:30 departures are in the last seven days
    split = fx.local_day(DAY, 11, 0)
    async with async_session() as db:
        bands = await exec_home.on_time_bands(db, CC, BRIGHTON, {
            "cur": (split, split + timedelta(days=7)), "prev": (split - timedelta(days=7), split)})
    assert bands["cur"]["judged"] == 4 and bands["prev"]["judged"] == 0


async def test_p2_two_compared_weeks_are_read_in_one_snapshot(week, monkeypatch):
    from app.services.report_builders import delivery_performance as dp

    opened = []
    real = dp.snapshot_like

    def counting(db):
        opened.append(db)
        return real(db)

    monkeypatch.setattr(dp, "snapshot_like", counting)
    async with async_session() as db:
        await exec_home.on_time_bands(db, CC, BRIGHTON, {
            "cur": (NOW - timedelta(days=7), NOW), "prev": (NOW - timedelta(days=14), NOW - timedelta(days=7))})
    assert len(opened) == 1


# ---- review 3 of part 2 ----

async def test_p3_site_performance_reads_its_two_weeks_together(week, monkeypatch):
    from app.services.teams import routine_reports

    reads = []
    real = exec_home.on_time_bands

    async def spying(db, cc, site, spans):
        reads.append(sorted(spans))
        return await real(db, cc, site, spans)

    monkeypatch.setattr(exec_home, "on_time_bands", spying)
    async with async_session() as db:
        await routine_reports.site_performance(db, CC, [BRIGHTON], NOW, target=0.98)
    # Brighton, then the whole customer: each compares its two weeks from one read
    assert reads == [["cur", "prev"], ["cur", "prev"]]
