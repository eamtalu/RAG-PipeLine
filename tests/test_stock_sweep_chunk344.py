"""Chunk 344: the Stock page's sweep writes one row per site and for "all", inside the enabled
company, under the keys the edge reads (`SITE#<id>#STOCK`, and `CO#<company>#...` beside it).

The scope is the one Issues and Watching use: the sweep reads through a session limited to the data
space's one enabled company and, for a site's row, to that site, so two companies that share a
warehouse code never meet in a row, and a fact that names no company is nobody's.
"""
import json
import uuid
from datetime import datetime, timedelta, timezone

from app.config.database import async_session
from app.persistence.models.analytics_fact import AnalyticsFact
from app.services.teams import stock_page
from app.services.teams.mirror import InMemoryMirrorWriter
from tests.test_sweeps_company_chunk286 import CC, _enable, _plant_today, clean  # noqa: F401

PK = f"EYE#{CC}"


async def test_a_sweep_writes_the_stock_row_for_all_and_each_site_under_the_company_key():
    await _plant_today()
    await _enable("701")
    mirror = InMemoryMirrorWriter()
    assert await stock_page.sweep_once(mirror, only=[CC]) == [CC]
    # chunk 349: each page row has its drill-down row beside it, under the same keys
    assert sorted(sk for _pk, sk in mirror.items) == [
        "CO#701#SITE#AAA#STOCK", "CO#701#SITE#AAA#STOCKEXTRA", "CO#701#SITE#all#STOCK", "CO#701#SITE#all#STOCKEXTRA",
        "SITE#AAA#STOCK", "SITE#AAA#STOCKEXTRA", "SITE#all#STOCK", "SITE#all#STOCKEXTRA"]
    extra = json.loads(mirror.items[(PK, "CO#701#SITE#AAA#STOCKEXTRA")].payload_json)
    assert extra["site_id"] == "AAA" and set(extra) >= {"repeat_short", "receipts"}
    row = json.loads(mirror.items[(PK, "CO#701#SITE#AAA#STOCK")].payload_json)
    assert row["site_id"] == "AAA" and set(row["queue"]) == set(stock_page.GROUPS)
    assert row["units_note"].endswith("No stock cost is connected.")


def _count(item: str, *, company: str | None, warehouse: str = "AAA") -> AnalyticsFact:
    when = datetime.now(timezone.utc) - timedelta(hours=1)
    return AnalyticsFact(
        id=uuid.uuid4(), customer_code=CC, source_transaction_id=uuid.uuid4(), source_started_at=when,
        source_version_hash=uuid.uuid4().hex[:8], revision=1, event_time=when, business_date=when.date(),
        method="ReportCount", status="success", company=company, warehouse=warehouse, item_number=item,
        user_name="COUNTER1", created_at=when,
        attributes={"Location": "A01A", "LotNumber": "L1", "CountedQuantity": "10", "BalanceQuantity": "30",
                    "InventoryNumber": "541"})


async def _short_items(*enabled: str) -> dict[str, list[str]]:
    await _enable(*enabled)
    mirror = InMemoryMirrorWriter()
    await stock_page.sweep_once(mirror, only=[CC])
    return {sk: sorted(e["item"] for e in json.loads(env.payload_json)["queue"]["shortages"])
            for (_pk, sk), env in mirror.items.items() if not sk.startswith("CO#") and sk.endswith("#STOCK")}


async def test_a_stock_row_holds_its_own_companys_and_its_own_sites_gaps_only():
    async with async_session() as db:
        db.add_all([_count("1", company="701"), _count("2", company="702"), _count("3", company=None),
                    _count("4", company="701", warehouse="BBB")])
        await db.commit()
    # 701: its gap at AAA on the site's row, and its other warehouse's on the whole company's only
    assert await _short_items("701") == {"SITE#all#STOCK": ["1", "4"], "SITE#AAA#STOCK": ["1"]}
    # 702 at the same warehouse code reads its own gap, never 701's
    assert await _short_items("702") == {"SITE#all#STOCK": ["2"], "SITE#AAA#STOCK": ["2"]}
    # no company enabled, or two: a closed scope, so nothing is read and nothing is added together
    assert await _short_items() == {"SITE#all#STOCK": [], "SITE#AAA#STOCK": []}
    assert await _short_items("701", "702") == {"SITE#all#STOCK": [], "SITE#AAA#STOCK": []}


async def test_a_drill_down_that_fails_does_not_stop_the_stock_page_being_written(monkeypatch):
    # third review, 16 Dec 2026: the optional row failing for "all" left the sites' own pages unwritten
    from app.services.teams import stock_extra

    async def broken(*_args, **_kwargs):
        raise RuntimeError("the drill-down read failed")

    monkeypatch.setattr(stock_extra, "compute", broken)
    await _plant_today()
    await _enable("701")
    mirror = InMemoryMirrorWriter()
    assert await stock_page.sweep_once(mirror, only=[CC]) == [CC]
    # every page row is written; beside each sits the row that says its drill-downs are not available
    pages = sorted(sk for _pk, sk in mirror.items if sk.endswith("#STOCK"))
    assert pages == ["CO#701#SITE#AAA#STOCK", "CO#701#SITE#all#STOCK", "SITE#AAA#STOCK", "SITE#all#STOCK"]
    assert all(json.loads(mirror.items[(PK, sk + "EXTRA")].payload_json)["available"] is False for sk in pages)


async def test_unchanged_drill_downs_stay_marked_written_through_thirty_minutes_of_healthy_sweeps(monkeypatch):
    # fourth review, 16 Dec 2026: the writer skips an unchanged row for up to 30 minutes, so the
    # drill-down row's own time says nothing about its health. The page row says it instead.
    from app.services.teams import stock_extra
    from app.services.teams.mirror import ChangeTracker

    clock = {"now": datetime(2026, 12, 16, 9, 0, tzinfo=timezone.utc)}

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock["now"]

    async def page(_db, _code, site=None, **_kw):
        return {"available": True, "as_of": clock["now"].isoformat(), "site_id": site.site_id if site else "all",
                "picked_so_far": clock["now"].minute}  # the page changes on every sweep

    async def extra(_db, _code, site=None, **_kw):
        return {"available": True, "as_of": clock["now"].isoformat(), "site_id": site.site_id if site else "all",
                "repeat_short": {"total": 1, "rows": []}, "receipts": {"total": 0, "rows": []}}  # nothing changes

    monkeypatch.setattr(stock_page, "datetime", Clock)
    monkeypatch.setattr(stock_page, "compute", page)
    monkeypatch.setattr(stock_extra, "compute", extra)
    await _plant_today()
    await _enable("701")
    mirror, tracker = InMemoryMirrorWriter(), ChangeTracker(max_age_seconds=1800)
    seen = []
    for minute in range(0, 31, 5):
        clock["now"] = datetime(2026, 12, 16, 9, minute, tzinfo=timezone.utc)
        assert await stock_page.sweep_once(mirror, only=[CC], tracker=tracker) == [CC]
        main = mirror.items[(PK, "CO#701#SITE#AAA#STOCK")]
        drill = mirror.items[(PK, "CO#701#SITE#AAA#STOCKEXTRA")]
        seen.append((minute, json.loads(drill.payload_json)["available"], main.as_of[14:16], drill.as_of[14:16]))
    # the page row is fresh at every sweep and the drill-down row stays available throughout; it
    # is only rewritten at minute 30, and that is healthy
    assert [state for _m, state, _p, _d in seen] == [True] * 7
    assert [page_minute for _m, _s, page_minute, _d in seen] == ["00", "05", "10", "15", "20", "25", "30"]
    assert [drill_minute for _m, _s, _p, drill_minute in seen] == ["00", "00", "00", "00", "00", "00", "30"]


async def test_drill_downs_that_fail_are_replaced_by_a_marker_so_old_ones_are_never_shown_as_current(monkeypatch):
    from app.services.teams import stock_extra

    await _plant_today()
    await _enable("701")
    mirror = InMemoryMirrorWriter()
    await stock_page.sweep_once(mirror, only=[CC])
    assert json.loads(mirror.items[(PK, "CO#701#SITE#AAA#STOCKEXTRA")].payload_json)["available"] is True

    async def broken(*_args, **_kwargs):
        raise RuntimeError("the drill-down read failed")

    monkeypatch.setattr(stock_extra, "compute", broken)
    await stock_page.sweep_once(mirror, only=[CC])
    marker = json.loads(mirror.items[(PK, "CO#701#SITE#AAA#STOCKEXTRA")].payload_json)
    assert (marker["available"], marker["site_id"]) == (False, "AAA") and "repeat_short" not in marker


async def test_a_stalled_drill_down_cannot_hold_back_the_stock_page(monkeypatch):
    # fifth review, 16 Dec 2026: the page row was written after its drill-downs, so a drill-down
    # that hung delayed every page. The page row is written first, and the drill-down has a time limit.
    import asyncio

    from app.services.teams import stock_extra

    events: list[str] = []

    class Recording(InMemoryMirrorWriter):
        async def put(self, envelope):
            events.append(envelope.sk)
            return await super().put(envelope)

    async def stalled(_db, _code, site=None, **_kw):
        events.append(f"drill-down starts for {site.site_id if site else 'all'}")
        await asyncio.sleep(3600)

    monkeypatch.setattr(stock_extra, "compute", stalled)
    monkeypatch.setattr(stock_extra, "EXTRA_SECONDS", 0.05)
    await _plant_today()
    await _enable("701")
    mirror = Recording()
    assert await asyncio.wait_for(stock_page.sweep_once(mirror, only=[CC]), timeout=10) == [CC]
    # every page row, of every site, is in the store before any drill-down is even started
    first_drill_down = min(at for at, event in enumerate(events) if event.startswith("drill-down starts"))
    pages = [at for at, event in enumerate(events) if event.endswith("#STOCK")]
    assert len(pages) == 4 and max(pages) < first_drill_down
    assert json.loads(mirror.items[(PK, "CO#701#SITE#AAA#STOCKEXTRA")].payload_json)["available"] is False


async def test_a_drill_down_row_the_store_refuses_still_leaves_every_page_written():
    # found by reading for the fault the third review found: the write, not only the read, is optional
    class RefusesDrillDowns(InMemoryMirrorWriter):
        async def put(self, envelope):
            if envelope.sk.endswith("#STOCKEXTRA"):
                raise RuntimeError("the store refused this row")
            return await super().put(envelope)

    await _plant_today()
    await _enable("701")
    mirror = RefusesDrillDowns()
    assert await stock_page.sweep_once(mirror, only=[CC]) == [CC]
    assert sorted(sk for _pk, sk in mirror.items) == [
        "CO#701#SITE#AAA#STOCK", "CO#701#SITE#all#STOCK", "SITE#AAA#STOCK", "SITE#all#STOCK"]
