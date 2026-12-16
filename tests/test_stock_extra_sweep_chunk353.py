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
from app.services.teams.mirror import InMemoryMirrorWriter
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
    mirror = InMemoryMirrorWriter()
    ages, writes = [], set()
    for minute in range(0, 121, 5):
        clock["now"] = datetime(2026, 12, 16, 9, 0, tzinfo=timezone.utc) + timedelta(minutes=minute)
        await stock_extra.sweep_once(mirror, only=[CC])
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
    mirror = RefusesLater()
    await stock_extra.sweep_once(mirror, only=[CC])
    mirror.is_refusing = True
    for minute in range(5, 106, 5):
        clock["now"] = datetime(2026, 12, 16, 9, 0, tzinfo=timezone.utc) + timedelta(minutes=minute)
        assert await stock_extra.sweep_once(mirror, only=[CC]) == [CC]  # it never raises
    written_at, fresh_for = _put_times(mirror, "CO#701#SITE#AAA#STOCKEXTRA")
    # the old row is still there, saying available, but it is 105 minutes old and says itself
    # that it may be trusted for 45: the edge hides it (tests/test_tab_v2_stock.py in the edge repo)
    assert clock["now"].timestamp() - written_at == 105 * 60 > fresh_for


async def test_the_consumers_drill_down_loop_runs_both_sweeps_with_the_modules_own_pace(monkeypatch):
    from app import teams_consumer

    calls = []
    stop = asyncio.Event()

    async def live(mirror, *, max_sites):
        calls.append("live")
        raise RuntimeError("one sweep failing must not stop the other")

    async def test_companies(mirror, *, max_sites):
        calls.append("test")
        stop.set()

    monkeypatch.setattr(teams_consumer.steps, "mirror_writer", lambda: InMemoryMirrorWriter())
    monkeypatch.setattr(stock_extra, "sweep_once", live)
    monkeypatch.setattr(teams_consumer.test_pages, "sweep_extras", test_companies)
    await asyncio.wait_for(teams_consumer._publish_stock_drill_downs_loop(stop), timeout=5)
    assert calls == ["live", "test"]


async def test_a_write_whose_answer_never_arrives_is_not_remembered_as_what_the_store_holds():
    # eighth review: the unit under the test-mode case, for every row that uses the tracker
    from app.services.teams.mirror import ChangeTracker, envelope, write_if_changed

    class LandsThenHangs(InMemoryMirrorWriter):
        def __init__(self):
            super().__init__()
            self.is_hanging, self.answer = False, asyncio.Event()

        async def put(self, env):
            stored = await super().put(env)
            if self.is_hanging:
                await self.answer.wait()
            return stored

    def row(payload):
        return envelope("site_stock_extra", CC, site_id="AAA", payload=payload, as_of="x", now=1000)

    mirror, tracker = LandsThenHangs(), ChangeTracker(max_age_seconds=1800)
    good, marker = {"available": True, "n": 1}, {"available": False}
    assert await write_if_changed(mirror, tracker, row(good), now=1000) is True
    mirror.is_hanging = True
    stopped = asyncio.create_task(write_if_changed(mirror, tracker, row(marker), now=1300))
    await asyncio.sleep(0.05)
    stopped.cancel()
    await asyncio.gather(stopped, return_exceptions=True)
    mirror.is_hanging = False
    assert json.loads(mirror.items[(PK, "SITE#AAA#STOCKEXTRA")].payload_json) == marker  # it landed
    # the same good figures as at 1000 must go out, although the tracker once wrote exactly these
    assert await write_if_changed(mirror, tracker, row(good), now=1600) is True
    assert json.loads(mirror.items[(PK, "SITE#AAA#STOCKEXTRA")].payload_json) == good
    # the stopped request is still under way, so nothing is taken for known yet: written again
    assert await write_if_changed(mirror, tracker, row(good), now=1900) is True
    # once the store has finished with it and a write has run alone, the row rests
    mirror.answer.set()
    await asyncio.sleep(0.05)
    assert await write_if_changed(mirror, tracker, row(good), now=2200) is True
    assert await write_if_changed(mirror, tracker, row(good), now=2500) is False


async def test_every_build_of_the_live_sweep_carries_a_larger_stamp_even_when_the_clock_stands_still(monkeypatch):
    # ninth and tenth reviews: the live sweep's rows carry the same stamp as the test companies' do
    from app.services.teams.mirror import ChangeTracker, envelope, write_if_changed

    instant = datetime(2026, 12, 16, 9, 5, tzinfo=timezone.utc)

    class Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            return instant

    seen = []

    async def extra(_db, _code, site=None, **_kw):
        return {"available": True, "as_of": "x", "site_id": site.site_id if site else "all", "build": len(seen)}

    monkeypatch.setattr(stock_extra, "datetime", Frozen)
    monkeypatch.setattr(stock_extra, "compute", extra)
    await _enable("701")
    mirror = InMemoryMirrorWriter()
    for _ in range(3):
        await stock_extra.sweep_once(mirror, only=[CC])
        seen.append(mirror.items[(PK, "CO#701#SITE#AAA#STOCKEXTRA")].source_version)
    assert seen[0] >= int(instant.timestamp() * 1_000_000) and seen[0] < seen[1] < seen[2]
    # a row with the first build's stamp, landing now, is refused by the store without an error
    old = envelope("site_stock_extra", CC, site_id="AAA", company_id="701", payload={"available": False},
                   as_of="x", now=1, source_version=seen[0])
    assert await write_if_changed(mirror, ChangeTracker(max_age_seconds=1800), old, now=1) is False
    assert json.loads(mirror.items[(PK, "CO#701#SITE#AAA#STOCKEXTRA")].payload_json)["available"] is True


async def test_a_version_that_a_newer_one_has_settled_is_dropped_even_if_the_newer_wrote_nothing():
    # tenth review, the unit under the test-mode case
    from app.services.teams.mirror import ChangeTracker, envelope, write_if_changed

    def row(payload, version):
        return envelope("site_stock_extra", CC, site_id="AAA", payload=payload, as_of="x", now=1000,
                        source_version=version)

    mirror, tracker = InMemoryMirrorWriter(), ChangeTracker(max_age_seconds=1800)
    good, marker = {"available": True, "n": 1}, {"available": False}
    assert await write_if_changed(mirror, tracker, row(good, 10), now=1000) is True
    assert await write_if_changed(mirror, tracker, row(good, 30), now=1300) is False  # unchanged: nothing written
    assert mirror.items[(PK, "SITE#AAA#STOCKEXTRA")].source_version == 10  # the store never saw 30
    assert await write_if_changed(mirror, tracker, row(marker, 20), now=1310) is False  # older than 30: dropped
    assert json.loads(mirror.items[(PK, "SITE#AAA#STOCKEXTRA")].payload_json) == good
    assert await write_if_changed(mirror, tracker, row(marker, 40), now=1320) is True  # a newer failure is stored


class AnswersLate(InMemoryMirrorWriter):
    """A store that saves every row at once but, while told to, keeps its answer back: the row
    is in the store, and the writer hears of it only when the test lets the answer go."""

    def __init__(self):
        super().__init__()
        self.is_keeping_answers, self.let_go, self.saved = False, asyncio.Event(), asyncio.Event()

    async def put(self, envelope):
        stored = await super().put(envelope)
        if self.is_keeping_answers:
            self.saved.set()
            await self.let_go.wait()
        return stored


async def test_answers_that_arrive_out_of_order_do_not_leave_the_memory_believing_the_older_row():
    # eleventh review, 16 Dec 2026: the store saved a healthy row, then a newer "not available"
    # row, but answered for the healthy one last. The memory of writes then held the healthy
    # figures while the store held the marker, and the next healthy pass skipped as unchanged.
    from app.services.teams.mirror import ChangeTracker, envelope, write_if_changed

    def row(payload, version):
        return envelope("site_stock_extra", CC, site_id="AAA", payload=payload, as_of="x", now=1000,
                        source_version=version)

    mirror, tracker = AnswersLate(), ChangeTracker(max_age_seconds=1800)
    good, marker = {"available": True, "n": 1}, {"available": False}
    held = lambda: json.loads(mirror.items[(PK, "SITE#AAA#STOCKEXTRA")].payload_json)  # noqa: E731
    # 1. the older healthy row is saved; its answer is kept back
    mirror.is_keeping_answers = True
    older = asyncio.create_task(write_if_changed(mirror, tracker, row(good, 10), now=1000))
    await asyncio.wait_for(mirror.saved.wait(), timeout=5)
    # 2. the newer marker is saved and answered
    mirror.is_keeping_answers = False
    assert await write_if_changed(mirror, tracker, row(marker, 20), now=1001) is True
    assert held() == marker
    # 3. only now does the older answer arrive
    mirror.let_go.set()
    assert await older is True
    # 4. the next healthy pass has the very figures of step 1: it must still replace the marker
    assert await write_if_changed(mirror, tracker, row(good, 30), now=1300) is True
    assert held() == good
    assert await write_if_changed(mirror, tracker, row(good, 40), now=1600) is False  # and then it rests


async def test_a_healthy_pass_replaces_a_marker_whose_answer_overtook_an_older_healthy_write(monkeypatch):
    # the same, through the sweep that writes the live rows
    async def healthy(_db, _code, site=None, **_kw):
        return {"available": True, "as_of": "x", "site_id": site.site_id if site else "all", "n": 1}

    async def broken(*_args, **_kwargs):
        raise RuntimeError("the drill-down read failed")

    state = lambda: {json.loads(env.payload_json)["available"]  # noqa: E731
                     for (_pk, sk), env in mirror.items.items() if sk.endswith("#STOCKEXTRA")}
    await _enable("701")
    mirror = AnswersLate()
    monkeypatch.setattr(stock_extra, "compute", healthy)
    mirror.is_keeping_answers = True
    older = asyncio.create_task(stock_extra.sweep_once(mirror, only=[CC]))  # stops at its first row's answer
    await asyncio.wait_for(mirror.saved.wait(), timeout=10)
    mirror.is_keeping_answers = False
    monkeypatch.setattr(stock_extra, "compute", broken)
    await stock_extra.sweep_once(mirror, only=[CC])  # the newer pass: "not available", saved and answered
    assert state() == {False}
    mirror.let_go.set()  # the older answer arrives; the older pass then goes on with broken reads
    await older
    monkeypatch.setattr(stock_extra, "compute", healthy)
    await stock_extra.sweep_once(mirror, only=[CC])
    assert state() == {True}


class LandsOnRelease(InMemoryMirrorWriter):
    """A store whose held writes are saved only when released, whatever became of the caller:
    the request goes on in its thread although the task that sent it was stopped."""

    def __init__(self):
        super().__init__()
        self.is_holding, self.release, self.sent = False, asyncio.Event(), asyncio.Event()

    async def _request(self, envelope):
        self.sent.set()
        await self.release.wait()
        return await InMemoryMirrorWriter.put(self, envelope)

    async def put(self, envelope):
        if self.is_holding:
            return await asyncio.shield(asyncio.ensure_future(self._request(envelope)))
        return await super().put(envelope)


async def test_a_stopped_write_is_still_counted_until_the_store_has_finished_with_it():
    # twelfth review, 16 Dec 2026: a write whose caller was stopped was no longer counted as under
    # way, although its request went on. A newer "not available" write, stopped while on its way,
    # landed after an older healthy write had been saved and answered: the memory then held the
    # healthy figures, the store the marker, and every later healthy pass skipped as unchanged.
    from app.services.teams.mirror import ChangeTracker, envelope, write_if_changed

    def row(payload, version):
        return envelope("site_stock_extra", CC, site_id="AAA", payload=payload, as_of="x", now=1000,
                        source_version=version)

    mirror, tracker = LandsOnRelease(), ChangeTracker(max_age_seconds=1800)
    good, marker = {"available": True, "n": 1}, {"available": False}
    held = lambda: json.loads(mirror.items[(PK, "SITE#AAA#STOCKEXTRA")].payload_json)  # noqa: E731
    # 1. the newer build's marker is sent, and its caller is stopped before the store has saved it
    mirror.is_holding = True
    stopped = asyncio.create_task(write_if_changed(mirror, tracker, row(marker, 20), now=1000))
    await asyncio.wait_for(mirror.sent.wait(), timeout=5)
    stopped.cancel()
    await asyncio.gather(stopped, return_exceptions=True)
    # 2. an older build's healthy row is saved and answered
    mirror.is_holding = False
    assert await write_if_changed(mirror, tracker, row(good, 10), now=1001) is True
    assert held() == good
    # 3. the stopped request finishes only now: its stamp is the newer, so the store takes it
    mirror.release.set()
    for _ in range(100):
        if held() == marker:
            break
        await asyncio.sleep(0.01)
    assert held() == marker
    await asyncio.sleep(0.05)  # let the writer hear that the request is over
    # 4. the next healthy pass has the very figures of step 2: it must still replace the marker
    assert await write_if_changed(mirror, tracker, row(good, 30), now=1300) is True
    assert held() == good
    assert await write_if_changed(mirror, tracker, row(good, 40), now=1600) is False  # and then it rests
