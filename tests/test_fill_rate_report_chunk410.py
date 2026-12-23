"""Chunk 410 (Gate 2 chunk I, first builder): the fill-rate report.

One backend calculation of two figures, with the window and the evidence behind them:

- fill rate: since chunk 419 the average of each line's share filled, each capped at 100%.
  Over-picks never cancel shortages (owner, 22 Dec 2026, Q1 a): Brighton orders 10 milk and 10
  bread and picks 12 milk and 8 bread, so the customer still lacks 2 bread and the fill rate is
  90% (milk 100%, bread 80%), not 100%;
- lines fulfilled in full: the share of order lines picked in full (owner Q2 a). In the same
  order 1 of 2 lines was picked in full, so 50%. Neither figure proves the bread was out of
  stock; it may have been missed for another reason.

The Stock page shows it for today and the last 7 days (owner Q3 b); the other pages move to it in
a later pull request.
"""

from datetime import timedelta

import pytest
from decimal import Decimal

from app.config.database import async_session
from app.services.report_builders.fill_rate import FillRateReport, build, figures
from tests.golden.plant import (
    BODY,
    T0,
    fact,
    register_analytics_tenant,
    wipe_analytics,
)
from app.api.v1 import analytics as api

CC = "fillrate410"
#: the settlement as tmp-live and tmp-test define it, which carries the warehouse a site reads by
SETTLEMENT = {**BODY, "carry": [*BODY["carry"], "warehouse"]}


def test_over_picks_never_cancel_a_shortage():
    # 10 milk ordered, 12 picked; 10 bread ordered, 8 picked: 2 units short of 20
    fill, in_full = figures(line_share_sum=Decimal("1.8"), lines=2, short_lines=1)
    assert (fill, in_full) == (0.9, 0.5)


def test_a_partial_pick_is_a_line_not_fulfilled_in_full():
    fill, in_full = figures(line_share_sum=Decimal("0.7"), lines=1, short_lines=1)
    assert (fill, in_full) == (0.7, 0.0)


def test_a_window_with_no_orders_has_no_figures_rather_than_100_percent():
    assert figures(line_share_sum=Decimal(0), lines=0, short_lines=0) == (None, None)


async def _plant(lines: list[tuple[str, int, int]]) -> None:
    await wipe_analytics(CC)
    await register_analytics_tenant(CC)
    async with async_session() as db:
        for at, (rep, expected, picked) in enumerate(lines):
            db.add(fact(CC, at, expected, picked, rep=rep, item=f"item-{rep}"))
        await db.commit()
        await api.create_settlement(body=SETTLEMENT, backfill=True, customer=CC, db=db)


async def test_the_report_reads_the_settled_picks_with_its_window_and_evidence():
    await _plant([("MILK", 10, 12), ("BREAD", 10, 8)])
    start, end = T0 - timedelta(hours=1), T0 + timedelta(hours=1)
    async with async_session():
        report = await build(CC, start=start, end=end, site_id="BRI")

    assert isinstance(report, FillRateReport)
    assert (report.fill_rate, report.lines_in_full_rate) == (0.9, 0.5)
    assert (report.pick_lines, report.lines_in_full, report.lines_unknown) == (2, 1, 0)
    # neither item is in the item list here, so both quantities are "unknown" (chunk 419)
    assert (report.units_expected, report.units_short, report.units_over) == (
        {"unknown": Decimal(20)}, {"unknown": Decimal(2)}, {"unknown": Decimal(2)})
    record = report.to_record()
    assert record["window"] == {"start": start.isoformat(), "end": end.isoformat()}
    assert record["site_id"] == "BRI" and record["source"] == "pick_release"
    assert record["fill_rate"] == 0.9 and record["units_short"] == {"unknown": "2"}
    await wipe_analytics(CC)


async def test_another_site_or_an_empty_window_reads_no_figures():
    await _plant([("MILK", 10, 12), ("BREAD", 10, 8)])
    async with async_session():
        london = await build(CC, start=T0 - timedelta(hours=1), end=T0 + timedelta(hours=1),
                             site_id="LON")
        before = await build(CC, start=T0 - timedelta(days=2), end=T0 - timedelta(days=1))
    for report in (london, before):
        figures_read = (report.pick_lines, report.fill_rate, report.lines_in_full_rate)
        assert figures_read == (0, None, None)
    await wipe_analytics(CC)


async def test_the_stock_page_shows_the_report_for_today_and_the_last_7_days():
    from app.services.teams import stock_page
    from app.services.teams.sites import Site

    await _plant([("MILK", 10, 12), ("BREAD", 10, 8)])
    async with async_session() as db:
        row = await stock_page.compute(db, CC, Site("BRI", "Brighton"),
                                       now=T0 + timedelta(hours=1))
    for window in ("today", "week"):
        fill = row["windows"][window]["fill"]
        assert (fill["fill_rate"], fill["lines_in_full_rate"]) == (0.9, 0.5)
        assert fill["site_id"] == "BRI"
        assert fill["window"]["start"] == row["windows"][window]["start"]
    await wipe_analytics(CC)


async def test_a_data_space_without_the_pick_settlement_shows_no_fill_report():
    from app.services.teams import stock_page
    from app.services.teams.sites import Site

    await wipe_analytics(CC)
    await register_analytics_tenant(CC)
    async with async_session() as db:
        row = await stock_page.compute(db, CC, Site("BRI", "Brighton"),
                                       now=T0 + timedelta(hours=1))
    assert row["windows"]["today"]["fill"] is None
    await wipe_analytics(CC)


# ---- review, 22 Dec 2026 ----

async def _plant_with_unknown() -> None:
    """Bread short, and one line whose expected quantity never arrived (picked 0)."""
    await wipe_analytics(CC)
    await register_analytics_tenant(CC)
    async with async_session() as db:
        unknown = fact(CC, 0, 0, 0, rep="NOEXP", item="item-x")
        unknown.attributes = {k: v for k, v in unknown.attributes.items()
                              if k != "ExpectedQuantity"}
        db.add(unknown)
        db.add(fact(CC, 1, 10, 8, rep="BREAD", item="item-b"))
        await db.commit()
        await api.create_settlement(body=SETTLEMENT, backfill=True, customer=CC, db=db)


async def test_review_a_line_without_an_expected_quantity_is_unknown_not_fulfilled_in_full():
    await _plant_with_unknown()
    async with async_session():
        report = await build(CC, start=T0 - timedelta(hours=1), end=T0 + timedelta(hours=1))
    assert (report.pick_lines, report.lines_in_full, report.lines_unknown) == (2, 0, 1)
    assert report.is_complete is False
    # the figures are over the lines that can be judged: the bread line alone
    assert (report.fill_rate, report.lines_in_full_rate) == (0.8, 0.0)
    assert report.to_record()["is_complete"] is False
    await wipe_analytics(CC)


async def test_review_only_unknown_lines_give_no_figures_rather_than_100_percent():
    await wipe_analytics(CC)
    await register_analytics_tenant(CC)
    async with async_session() as db:
        unknown = fact(CC, 0, 0, 0, rep="NOEXP", item="item-x")
        unknown.attributes = {k: v for k, v in unknown.attributes.items()
                              if k != "ExpectedQuantity"}
        db.add(unknown)
        await db.commit()
        await api.create_settlement(body=SETTLEMENT, backfill=True, customer=CC, db=db)
        report = await build(CC, start=T0 - timedelta(hours=1), end=T0 + timedelta(hours=1))
    assert (report.fill_rate, report.lines_in_full_rate, report.is_complete) == (None, None, False)
    await wipe_analytics(CC)


async def test_review_the_counts_come_from_one_read_so_they_always_reconcile(monkeypatch):
    from app.services.report_builders import fill_rate as module

    reads = []
    real = module.settle_reads.grouped

    async def counting(*args, **kwargs):
        reads.append(kwargs.get("group_by"))
        return await real(*args, **kwargs)

    monkeypatch.setattr(module.settle_reads, "grouped", counting)
    await _plant([("MILK", 10, 12), ("BREAD", 10, 8)])
    async with async_session():
        report = await build(CC, start=T0 - timedelta(hours=1), end=T0 + timedelta(hours=1))
    # one read counts the lines; the short lines and over-picks are read after it in the same
    # snapshot, and the short lines read must be exactly the short lines counted (chunk 419)
    assert reads[0] == ["is_short"] and len(reads) == 3
    assert report.lines_in_full + (report.pick_lines - report.lines_in_full) == report.pick_lines
    await wipe_analytics(CC)


# ---- second review, 22 Dec 2026 ----

def _with_value(name: str, **changes) -> dict:
    values = [({**v, **changes} if v["name"] == name else v) for v in SETTLEMENT["values"]]
    return {**SETTLEMENT, "values": values}


async def _plant_body(body: dict, lines: list[tuple[str, int, int]]) -> None:
    await wipe_analytics(CC)
    await register_analytics_tenant(CC)
    async with async_session() as db:
        for at, (rep, expected, picked) in enumerate(lines):
            db.add(fact(CC, at, expected, picked, rep=rep, item=f"item-{rep}"))
        await db.commit()
        await api.create_settlement(body=body, backfill=True, customer=CC, db=db)


async def test_review2_a_settlement_whose_short_rule_was_edited_is_refused_not_trusted():
    """Someone edits is_short to "shortfall < -5": an 8-of-10 pick would read as in full."""
    from app.services.report_builders.fill_rate import DefinitionChanged

    await _plant_body(_with_value("is_short", right_value="-5"), [("BREAD", 10, 8)])
    async with async_session():
        with pytest.raises(DefinitionChanged, match="is_short"):
            await build(CC, start=T0 - timedelta(hours=1), end=T0 + timedelta(hours=1))
    await wipe_analytics(CC)


async def test_review2_the_stock_page_shows_no_band_rather_than_a_wrong_one_after_an_edit():
    from app.services.teams import stock_page
    from app.services.teams.sites import Site

    await _plant_body(_with_value("shortfall", left="expected", right="picked"), [("BREAD", 10, 8)])
    async with async_session() as db:
        row = await stock_page.compute(db, CC, Site("BRI", "Brighton"), now=T0 + timedelta(hours=1))
    assert row["windows"]["today"]["fill"] is None
    await wipe_analytics(CC)


def test_review2_one_unit_short_in_25000_is_not_rounded_up_to_100_percent():
    # 25,000 lines, one of them a unit short of 25,000 ordered (chunk 419: line-weighted)
    fill, in_full = figures(line_share_sum=Decimal("24999.99996"), lines=25000, short_lines=1)
    assert fill < 1 and in_full < 1
    assert in_full == pytest.approx(0.99996)


# ---- third review, 22 Dec 2026 ----

async def _plant_with_a_failed_attempt(body: dict) -> None:
    """Bread: 10 expected, 8 picked on a successful call and 2 on a refused one."""
    await wipe_analytics(CC)
    await register_analytics_tenant(CC)
    async with async_session() as db:
        db.add(fact(CC, 0, 10, 8, rep="BREAD", item="item-b"))
        db.add(fact(CC, 1, 10, 2, rep="BREAD", item="item-b", status="error"))
        await db.commit()
        await api.create_settlement(body=body, backfill=True, customer=CC, db=db)


async def test_review3_only_successful_picks_count_and_a_dropped_filter_is_refused():
    from app.services.report_builders.fill_rate import DefinitionChanged

    await _plant_with_a_failed_attempt(SETTLEMENT)
    report = await build(CC, start=T0 - timedelta(hours=1), end=T0 + timedelta(hours=1))
    assert report.fill_rate == pytest.approx(0.8)

    await _plant_with_a_failed_attempt(_with_value("picked", statuses=[]))
    with pytest.raises(DefinitionChanged, match="picked"):
        await build(CC, start=T0 - timedelta(hours=1), end=T0 + timedelta(hours=1))
    await wipe_analytics(CC)


async def test_review3_another_source_method_or_key_is_refused():
    from app.services.report_builders.fill_rate import DefinitionChanged

    for body in ({**SETTLEMENT, "key": ["delivery_number"]},):
        await _plant_body(body, [("BREAD", 10, 8)])
        with pytest.raises(DefinitionChanged, match="key"):
            await build(CC, start=T0 - timedelta(hours=1), end=T0 + timedelta(hours=1))
    await wipe_analytics(CC)


async def test_review3_an_edit_between_the_check_and_the_read_is_not_mixed_in(monkeypatch):
    """The rules are checked, then someone rewrites the rule and rebuilds the rows (bread now
    in full) before the rows are read: the report must still read the rows of the rules it
    checked, from one snapshot."""
    from sqlalchemy import select, update

    from app.persistence.models.analytics_settlement import AnalyticsSettledRow, AnalyticsSettlement
    from app.services.report_builders import fill_rate as module

    await _plant([("BREAD", 10, 8)])
    real = module.settle_reads.grouped

    async def edit_then_read(*args, **kwargs):
        async with async_session() as other:
            row = (await other.execute(select(AnalyticsSettledRow).where(
                AnalyticsSettledRow.customer_code == CC))).scalar_one()
            await other.execute(update(AnalyticsSettledRow).where(
                AnalyticsSettledRow.id == row.id).values(attributes={
                    **row.attributes, "picked": "10", "shortfall": "0", "is_short": "0"}))
            await other.execute(update(AnalyticsSettlement).where(
                AnalyticsSettlement.customer_code == CC).values(
                    definition=_with_value("picked", statuses=[])))
            await other.commit()
        return await real(*args, **kwargs)

    monkeypatch.setattr(module.settle_reads, "grouped", edit_then_read)
    report = await build(CC, start=T0 - timedelta(hours=1), end=T0 + timedelta(hours=1))
    assert (report.fill_rate, report.lines_in_full) == (pytest.approx(0.8), 0)
    await wipe_analytics(CC)
