"""Chunk 353 (sixth review, 16 Dec 2026): the Stock drill-downs have a sweep and a loop of their own.

Two gaps were left: a drill-down row that could not be replaced, not even by the row that says so,
stayed in the store looking current for as long as the writes kept failing; and one customer's
drill-downs were built before the next customer's Stock page. Both are pinned here.
"""
import asyncio
import json
from datetime import datetime, timedelta, timezone

from sqlalchemy import delete

from app.config.database import async_session
from app.persistence.models.tenant_site import TenantSite
from app.persistence.repositories.site_repository import SiteRepository
from app.services.teams import stock_extra, stock_page
from app.services.teams.mirror import ChangeTracker, InMemoryMirrorWriter
from tests import forecast_fixtures as fx
from tests.company_fixtures import enabled_company
from tests.test_sweeps_company_chunk286 import CC, _enable, _plant_today, clean  # noqa: F401

PK = f"EYE#{CC}"
OTHER = "test_c353"


async def _second_customer():
    await fx.wipe(OTHER)
    await fx.seed_tenant(OTHER)
    async with async_session() as db:
        await SiteRepository(db).upsert(OTHER, "BBB", "Beta", sort_order=1)
        db.add(enabled_company(OTHER, "801"))
        await db.commit()


async def _forget_second_customer():
    async with async_session() as db:
        await db.execute(delete(TenantSite).where(TenantSite.customer_code == OTHER))
        await db.commit()
    await fx.wipe(OTHER)


class Recording(InMemoryMirrorWriter):
    def __init__(self):
        super().__init__()
        self.events: list[str] = []

    async def put(self, envelope):
        self.events.append(f"{envelope.pk} {envelope.sk}")
        return await super().put(envelope)


async def test_one_customers_stalled_drill_down_delays_no_other_customers_stock_page(monkeypatch):
    # the page sweep builds no drill-down at all any more: they have a sweep of their own
    started: list[str] = []

    async def stalled(_db, code, site=None, **_kw):
        started.append(code)
        await asyncio.sleep(3600)

    monkeypatch.setattr(stock_extra, "compute", stalled)
    monkeypatch.setattr(stock_extra, "EXTRA_SECONDS", 0.05)
    await _plant_today()
    await _enable("701")
    await _second_customer()
    try:
        mirror = Recording()
        assert await asyncio.wait_for(stock_page.sweep_once(mirror, only=[CC, OTHER]), timeout=10) == [CC, OTHER]
        assert started == []  # no drill-down ran inside the page sweep
        assert any(event.startswith(f"EYE#{OTHER} ") and event.endswith("#STOCK") for event in mirror.events)
        assert not any(event.endswith("#STOCKEXTRA") for event in mirror.events)
        # the drill-downs' own sweep writes them, for both customers
        assert await asyncio.wait_for(stock_extra.sweep_once(mirror, only=[CC, OTHER]), timeout=10) == [CC, OTHER]
        assert set(started) == {CC, OTHER}
    finally:
        await _forget_second_customer()


def _put_times(mirror: InMemoryMirrorWriter, sk: str) -> tuple[int, int]:
    row = mirror.items[(PK, sk)]
    return row.written_at, json.loads(row.payload_json)["fresh_for_seconds"]


async def test_a_drill_down_row_says_how_long_it_may_be_trusted_and_healthy_sweeps_stay_inside_that(monkeypatch):
    # an unchanged row is skipped for up to 30 minutes; the row's own limit is longer than that,
    # so two hours of healthy five-minute sweeps never show a row past its limit
    clock = {"now": datetime(2026, 12, 16, 9, 0, tzinfo=timezone.utc)}

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock["now"]

    async def extra(_db, _code, site=None, **_kw):
        return {"available": True, "as_of": clock["now"].isoformat(), "site_id": site.site_id if site else "all",
                "repeat_short": {"total": 1, "rows": []}, "receipts": {"total": 0, "rows": []}}  # nothing changes

    monkeypatch.setattr(stock_extra, "datetime", Clock)
    monkeypatch.setattr(stock_extra, "compute", extra)
    await _enable("701")
    mirror, tracker = InMemoryMirrorWriter(), ChangeTracker(max_age_seconds=stock_extra.SKIP_SECONDS)
    ages, writes = [], set()
    for minute in range(0, 121, 5):
        clock["now"] = datetime(2026, 12, 16, 9, 0, tzinfo=timezone.utc) + timedelta(minutes=minute)
        await stock_extra.sweep_once(mirror, only=[CC], tracker=tracker)
        written_at, fresh_for = _put_times(mirror, "CO#701#SITE#AAA#STOCKEXTRA")
        ages.append(clock["now"].timestamp() - written_at)
        writes.add(written_at)
        assert ages[-1] <= fresh_for
    assert len(writes) == 5 and max(ages) == 25 * 60  # written at 0, 30, 60, 90 and 120 minutes only
    assert fresh_for == stock_extra.FRESH_SECONDS > stock_extra.SKIP_SECONDS + stock_extra.PASS_SECONDS


async def test_when_neither_the_row_nor_the_marker_can_be_stored_the_old_row_runs_out(monkeypatch):
    # the reviewer's case: the store refuses both writes for 105 minutes while the page refreshes
    clock = {"now": datetime(2026, 12, 16, 9, 0, tzinfo=timezone.utc)}

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock["now"]

    class RefusesLater(InMemoryMirrorWriter):
        is_refusing = False

        async def put(self, envelope):
            if self.is_refusing and envelope.sk.endswith("#STOCKEXTRA"):
                raise RuntimeError("the store refused this row")
            return await super().put(envelope)

    monkeypatch.setattr(stock_extra, "datetime", Clock)
    await _plant_today()
    await _enable("701")
    mirror, tracker = RefusesLater(), ChangeTracker(max_age_seconds=stock_extra.SKIP_SECONDS)
    await stock_extra.sweep_once(mirror, only=[CC], tracker=tracker)
    mirror.is_refusing = True
    for minute in range(5, 106, 5):
        clock["now"] = datetime(2026, 12, 16, 9, 0, tzinfo=timezone.utc) + timedelta(minutes=minute)
        assert await stock_extra.sweep_once(mirror, only=[CC], tracker=tracker) == [CC]  # it never raises
    written_at, fresh_for = _put_times(mirror, "CO#701#SITE#AAA#STOCKEXTRA")
    # the old row is still there, saying available, but it is 105 minutes old and says itself
    # that it may be trusted for 45: the edge hides it (tests/test_tab_v2_stock.py in the edge repo)
    assert clock["now"].timestamp() - written_at == 105 * 60 > fresh_for


async def test_a_tracker_that_would_skip_longer_than_the_rows_limit_allows_is_not_used(monkeypatch):
    clock = {"now": datetime(2026, 12, 16, 9, 0, tzinfo=timezone.utc)}

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock["now"]

    async def extra(_db, _code, site=None, **_kw):
        return {"available": True, "as_of": "x", "site_id": site.site_id if site else "all"}

    monkeypatch.setattr(stock_extra, "datetime", Clock)
    monkeypatch.setattr(stock_extra, "compute", extra)
    await _enable("701")
    mirror, slow = InMemoryMirrorWriter(), ChangeTracker(max_age_seconds=6 * 3600)
    await stock_extra.sweep_once(mirror, only=[CC], tracker=slow)
    clock["now"] += timedelta(minutes=5)
    await stock_extra.sweep_once(mirror, only=[CC], tracker=slow)
    assert _put_times(mirror, "CO#701#SITE#AAA#STOCKEXTRA")[0] == clock["now"].timestamp()


async def test_the_consumers_drill_down_loop_runs_both_sweeps_with_the_modules_own_pace(monkeypatch):
    from app import teams_consumer

    calls = []
    stop = asyncio.Event()

    async def live(mirror, *, tracker, max_sites):
        calls.append(("live", tracker.max_age_seconds))
        raise RuntimeError("one sweep failing must not stop the other")

    async def test_companies(mirror, *, tracker, max_sites):
        calls.append(("test", tracker.max_age_seconds))
        stop.set()

    monkeypatch.setattr(teams_consumer.steps, "mirror_writer", lambda: InMemoryMirrorWriter())
    monkeypatch.setattr(stock_extra, "sweep_once", live)
    monkeypatch.setattr(teams_consumer.test_pages, "sweep_extras", test_companies)
    await asyncio.wait_for(teams_consumer._publish_stock_drill_downs_loop(stop), timeout=5)
    assert calls == [("live", stock_extra.SKIP_SECONDS), ("test", stock_extra.SKIP_SECONDS)]
