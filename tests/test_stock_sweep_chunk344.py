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
    assert sorted(sk for _pk, sk in mirror.items) == [
        "CO#701#SITE#AAA#STOCK", "CO#701#SITE#all#STOCK", "SITE#AAA#STOCK", "SITE#all#STOCK"]
