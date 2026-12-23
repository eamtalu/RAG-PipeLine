"""Chunk 419: fill rate version 2 (owner, 23 Dec 2026, Q1 a).

- Fill rate is line-weighted: the average of each pick line's share filled, each line capped at
  100%. Brighton orders 10 milk and 10 bread and picks 12 milk and 8 bread: milk 100%, bread 80%,
  fill rate 90%. The extra milk never hides the missing bread.
- "Pick lines fulfilled in full" stays a separate figure: 1 of those 2 lines, 50%.
- Shortages are reported per unit kind from the item list ("2 EA, 3 KG"), never summed into
  "5 units"; an item with no known unit is "unknown", never counted as EA.
"""

from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from app.api.v1 import analytics as api
from app.config.database import async_session
from app.persistence.models.analytics_lookup import AnalyticsLookupValue
from app.services.report_builders.fill_rate import PickLineFact, build, report_from_lines
from tests.golden.plant import BODY, T0, fact, register_analytics_tenant, wipe_analytics

CC = "fillrate419"
SETTLEMENT = {**BODY, "carry": [*BODY["carry"], "warehouse"]}
BEGINNING = datetime(2000, 1, 1, tzinfo=timezone.utc)
DAY = (datetime(2026, 12, 21, tzinfo=timezone.utc), datetime(2026, 12, 22, tzinfo=timezone.utc))


def _report(*lines):
    return report_from_lines([PickLineFact(Decimal(e), Decimal(p), u) for e, p, u in lines],
                             site_id="BRI", start=DAY[0], end=DAY[1])


def test_the_owners_example_milk_counts_100_bread_80_so_90_percent():
    report = _report(("10", "12", "EA"), ("10", "8", "EA"))
    assert (report.fill_rate, report.lines_in_full_rate) == (0.9, 0.5)
    assert report.units_short == {"EA": Decimal(2)}
    assert report.units_over == {"EA": Decimal(2)}


def test_each_line_weighs_the_same_whatever_its_unit_or_size():
    # 1 KG of cheese ordered, half picked; 40 tins ordered, all picked: (50% + 100%) / 2
    report = _report(("1", "0.5", "KG"), ("40", "40", "EA"))
    assert report.fill_rate == 0.75
    assert report.units_short == {"KG": Decimal("0.5")}


def test_shortages_are_never_added_across_units():
    report = _report(("10", "8", "EA"), ("5", "2", "KG"), ("4", "3", None))
    assert report.units_short == {"EA": Decimal(2), "KG": Decimal(3), "unknown": Decimal(1)}
    record = report.to_record()
    assert record["units_short"] == {"EA": "2", "KG": "3", "unknown": "1"}
    # units ordered are per unit too, never one sum across kinds
    assert record["units_expected"] == {"EA": "10", "KG": "5", "unknown": "4"}


def test_a_window_with_no_judged_line_has_no_fill_rate_rather_than_100_percent():
    report = _report()
    assert (report.fill_rate, report.lines_in_full_rate, report.units_short) == (None, None, {})


def test_one_line_a_millionth_short_is_not_shown_as_100_percent():
    report = _report(*([("1", "1", "EA")] * 999), ("1000000", "999999", "EA"))
    assert report.fill_rate < 1.0


# ---- the WMS builder, from settled pick lines and the item list ----

async def _plant(lines, units: dict[str, str]) -> None:
    await wipe_analytics(CC)
    await register_analytics_tenant(CC)
    async with async_session() as db:
        for at, (rep, expected, picked) in enumerate(lines):
            db.add(fact(CC, at, expected, picked, rep=rep, item=f"item-{rep}"))
        for rep, unit in units.items():
            db.add(AnalyticsLookupValue(
                customer_code=CC, company=None, lookup="item description", key=f"item-{rep}",
                attribute="basic_uom", value=unit, valid_from=BEGINNING,
                first_seen_at=BEGINNING, last_seen_at=BEGINNING))
        await db.commit()
        await api.create_settlement(body=SETTLEMENT, backfill=True, customer=CC, db=db)


async def test_the_builder_weighs_lines_and_reports_shortages_per_unit():
    await _plant([("MILK", 10, 12), ("BREAD", 10, 8), ("CHEESE", 2, 1), ("SALT", 4, 1)],
                 {"MILK": "EA", "BREAD": "ea", "CHEESE": "KG"})
    report = await build(CC, start=T0 - timedelta(hours=1), end=T0 + timedelta(hours=1),
                         site_id="BRI")
    # milk 1, bread 0.8, cheese 0.5, salt 0.25: 2.55 / 4
    assert report.fill_rate == pytest.approx(0.6375)
    assert report.lines_in_full_rate == 0.25
    # salt has no unit in the item list, so its 3 short are "unknown", never EA
    assert report.units_short == {"EA": Decimal(2), "KG": Decimal(1), "unknown": Decimal(3)}
    assert report.units_over == {"EA": Decimal(2)}
    await wipe_analytics(CC)


async def test_the_builder_without_short_lines_is_100_percent_and_nothing_short():
    await _plant([("MILK", 10, 10), ("BREAD", 10, 11)], {"MILK": "EA", "BREAD": "EA"})
    report = await build(CC, start=T0 - timedelta(hours=1), end=T0 + timedelta(hours=1))
    assert (report.fill_rate, report.lines_in_full_rate, report.units_short) == (1.0, 1.0, {})
    await wipe_analytics(CC)


# ---- the canonical record every fill-rate source returns ----

def test_the_contract_holds_a_record_to_its_own_line_shares():
    from app.services.source_adapters.canonical import FILL_RATE_CONTRACT
    from app.services.source_adapters.contract import AdapterUnavailable

    record = _report(("10", "12", "EA"), ("10", "8", "EA")).to_record()
    FILL_RATE_CONTRACT.check(record)
    for broken in ({**record, "fill_rate": 0.95}, {**record, "units_short": "2"},
                   {**record, "units_short": {}}, {**record, "units_short": {"EA": "-2"}},
                   {**record, "line_share_sum": "2"}):
        with pytest.raises(AdapterUnavailable):
            FILL_RATE_CONTRACT.check(broken)


def test_a_complete_list_of_rows_gives_the_same_shortages_per_unit():
    from app.services.source_adapters.canonical import rows_problems

    record = _report(("10", "8", "EA"), ("5", "2", "KG")).to_record()
    rows = [{"key": "L1", "company": None, "warehouse": "BRI", "at": "2026-12-21T09:00:00+00:00",
             "expected": "10", "picked": "8", "unit": "EA"},
            {"key": "L2", "company": None, "warehouse": "BRI", "at": "2026-12-21T09:05:00+00:00",
             "expected": "5", "picked": "2", "unit": "KG"}]
    kwargs = dict(places=((None, "BRI"),), start=DAY[0], end=DAY[1])
    assert rows_problems(rows, 2, record, "short", 50, **kwargs) == []
    rows[1]["unit"] = "EA"
    assert rows_problems(rows, 2, record, "short", 50, **kwargs) != []


# ---- the dictionary and the governed answer ----

def test_the_dictionary_drafts_say_line_weighted_and_per_unit():
    from app.services.business_dictionary.seed import SEED

    by_key = {draft.key: draft for draft in SEED}
    assert "each pick line's share" in by_key["fill_rate"].counts
    assert by_key["fill_rate"].unit == "share of lines"
    assert by_key["units_short"].unit == "units per kind"
    assert "never added" in by_key["units_short"].counts


def test_a_governed_answer_shows_shortages_per_unit():
    from app.agent.runtime.governed import format_value

    assert format_value({"EA": "2", "KG": "3"}, "units per kind") == "2 EA, 3 KG"
    assert format_value({}, "units per kind") == "none"


# ---- Codex's first review of chunk 419 ----

from tests.test_metric_tool_chunk413 import BRIGHTON, DAY as DAY413, KEY as KEY413  # noqa: E402
from tests import test_metric_tool_chunk413 as metric413  # noqa: E402

#: the published fill rate of chunk 413's tests, mapped to the WMS builder for Brighton
served = metric413.served


async def _set_builder(key: str, builder: str) -> None:
    from sqlalchemy import update

    from app.persistence.models.business_dictionary import DictionaryMetric

    async with async_session() as db:
        await db.execute(update(DictionaryMetric).where(DictionaryMetric.metric_key == key)
                         .values(builder=builder))
        await db.commit()


async def test_r1_a_definition_published_for_the_earlier_formula_is_refused(served):
    import json

    from app.services.analytics_agent import metric_tools

    # fill rate v1 published before chunk 419 named the unit-weighted builder "fill_rate"
    await _set_builder(KEY413, "fill_rate")
    out = json.loads(await metric_tools.run_metric_tool(
        BRIGHTON, {"metric": KEY413, "start": str(DAY413), "end": str(DAY413)}))
    assert out.get("unsupported") == "definition_mismatch" and "value" not in out
    # the same definition naming this build's formula is served
    await _set_builder(KEY413, "fill_rate.2")
    out = json.loads(await metric_tools.run_metric_tool(
        BRIGHTON, {"metric": KEY413, "start": str(DAY413), "end": str(DAY413)}))
    assert out["value"] == 0.9


async def test_r1_seeding_updates_a_changed_draft_and_adds_a_version_beside_a_published_one(
        monkeypatch):
    from scripts import business_dictionary as script
    from tests.test_business_dictionary_chunk411 import DRAFT, KEY, OWNER, NOW, _wipe

    from app.services.business_dictionary import metrics as dictionary

    monkeypatch.setattr(script, "SEED", (DRAFT,))
    await _wipe()
    # a v1 draft written for the earlier formula is brought up to the code's proposal
    await dictionary.create_draft(DRAFT, by=OWNER, now=NOW)
    await _set_builder(KEY, "fill_rate")
    assert await script.seed(OWNER) == [f"{KEY} v1 updated"]
    assert (await dictionary.version(KEY, 1)).builder == "fill_rate.2"
    assert await script.seed(OWNER) == []
    # a published v1 of the earlier formula keeps its meaning; the new one waits as v2
    await dictionary.grant_publisher(OWNER, scope="*", granted_by="server operator", now=NOW)
    await dictionary.approve(KEY, 1, by=OWNER, now=NOW)
    await dictionary.publish(KEY, 1, by=OWNER, now=NOW)
    await _set_builder(KEY, "fill_rate")
    assert await script.seed(OWNER) == [f"{KEY} v2"]
    assert (await dictionary.version(KEY, 1)).builder == "fill_rate"
    assert (await dictionary.version(KEY, 2)).status == "draft"
    await _wipe()


async def test_r2_a_unit_change_within_the_window_never_mixes_cases_and_eaches():
    await wipe_analytics(CC)
    await register_analytics_tenant(CC)
    change = T0 + timedelta(minutes=30)
    async with async_session() as db:
        # salt is picked short by the case before the change and by the each after it
        db.add(fact(CC, 0, 10, 8, rep="SALT1", item="item-SALT"))
        db.add(fact(CC, 60, 10, 7, rep="SALT2", item="item-SALT"))
        for unit, start, end in (("CS", BEGINNING, change), ("EA", change, None)):
            db.add(AnalyticsLookupValue(
                customer_code=CC, company=None, lookup="item description", key="item-SALT",
                attribute="basic_uom", value=unit, valid_from=start, valid_to=end,
                first_seen_at=start, last_seen_at=start))
        await db.commit()
        await api.create_settlement(body=SETTLEMENT, backfill=True, customer=CC, db=db)
    report = await build(CC, start=T0 - timedelta(hours=1), end=T0 + timedelta(hours=2))
    assert report.units_short == {"CS": Decimal(2), "EA": Decimal(3)}
    await wipe_analytics(CC)


def test_r3_a_complete_short_list_agrees_despite_decimal_rounding():
    from app.services.source_adapters.canonical import rows_problems

    record = _report(("1", "1", "EA"), ("3", "1", "EA")).to_record()
    rows = [{"key": "L2", "company": None, "warehouse": "BRI",
             "at": "2026-12-21T09:00:00+00:00", "expected": "3", "picked": "1", "unit": "EA"}]
    assert rows_problems(rows, 1, record, "short", 50, places=((None, "BRI"),),
                         start=DAY[0], end=DAY[1]) == []


async def test_r4_units_are_read_in_batches_so_a_large_window_stays_under_the_limit(monkeypatch):
    from app.services.analytics import item_units, lookup_store

    calls = []
    real = lookup_store.resolver

    async def counting(*args, **kwargs):
        calls.append(len(args[2][item_units.DESCRIPTION_LOOKUP]))
        return await real(*args, **kwargs)

    monkeypatch.setattr(item_units, "BATCH", 2)
    monkeypatch.setattr(item_units.lookup_store, "resolver", counting)
    await wipe_analytics(CC)
    await register_analytics_tenant(CC)
    async with async_session() as db:
        for n in range(5):
            db.add(AnalyticsLookupValue(
                customer_code=CC, company=None, lookup="item description", key=f"i{n}",
                attribute="basic_uom", value="KG", valid_from=BEGINNING,
                first_seen_at=BEGINNING, last_seen_at=BEGINNING))
        await db.commit()
        units = await item_units.units_of(db, CC, {(None, f"i{n}") for n in range(5)}, T0)
    assert calls == [2, 2, 1] and len(units) == 5
    await wipe_analytics(CC)


# ---- Codex's second review of chunk 419 ----

async def test_r5_a_busy_week_of_full_picks_keeps_its_report():
    # many lines in full on a few items: one grouped read, never one row per line (fourth
    # review: no cap on lines or item-days can refuse a valid window)
    lines = [(f"MILK{n}", 10, 10) for n in range(6)] + [("BREAD", 10, 8)]
    await wipe_analytics(CC)
    await register_analytics_tenant(CC)
    async with async_session() as db:
        for at, (rep, expected, picked) in enumerate(lines):
            item = "item-BREAD" if rep == "BREAD" else "item-MILK"
            db.add(fact(CC, at, expected, picked, rep=rep, item=item))
        await db.commit()
        await api.create_settlement(body=SETTLEMENT, backfill=True, customer=CC, db=db)
    report = await build(CC, start=T0 - timedelta(hours=1), end=T0 + timedelta(hours=1))
    assert report.fill_rate == pytest.approx(6.8 / 7)
    assert report.units_expected == {"unknown": Decimal(70)}
    await wipe_analytics(CC)


async def test_r5_lines_in_full_of_an_item_whose_unit_changed_are_split_at_the_change():
    await wipe_analytics(CC)
    await register_analytics_tenant(CC)
    change = T0 + timedelta(minutes=30)
    async with async_session() as db:
        db.add(fact(CC, 0, 10, 12, rep="SALT1", item="item-SALT"))    # 2 over, by the case
        db.add(fact(CC, 60, 10, 13, rep="SALT2", item="item-SALT"))   # 3 over, by the each
        for unit, begin, finish in (("CS", BEGINNING, change), ("EA", change, None)):
            db.add(AnalyticsLookupValue(
                customer_code=CC, company=None, lookup="item description", key="item-SALT",
                attribute="basic_uom", value=unit, valid_from=begin, valid_to=finish,
                first_seen_at=begin, last_seen_at=begin))
        await db.commit()
        await api.create_settlement(body=SETTLEMENT, backfill=True, customer=CC, db=db)
    report = await build(CC, start=T0 - timedelta(hours=1), end=T0 + timedelta(hours=2))
    assert report.units_over == {"CS": Decimal(2), "EA": Decimal(3)}
    assert report.units_expected == {"CS": Decimal(10), "EA": Decimal(10)}
    await wipe_analytics(CC)


def test_r6_a_cut_short_list_is_held_to_the_short_lines_own_shares():
    from app.services.source_adapters.canonical import rows_problems

    # one line in full and two short lines worth 0.1 each: the short lines share 0.2 in all
    record = _report(("1", "1", "EA"), ("10", "1", "EA"), ("10", "1", "EA")).to_record()
    claims_more = [{"key": "L2", "company": None, "warehouse": "BRI",
                    "at": "2026-12-21T09:00:00+00:00", "expected": "10", "picked": "9",
                    "unit": "EA"}]
    problems = rows_problems(claims_more, 2, record, "short", 1, places=((None, "BRI"),),
                             start=DAY[0], end=DAY[1])
    assert any("line_share_sum" in problem for problem in problems)


# ---- Codex's third review of chunk 419 ----

async def _plant_salt_change(facts) -> None:
    await wipe_analytics(CC)
    await register_analytics_tenant(CC)
    change = T0 + timedelta(minutes=30)
    async with async_session() as db:
        for row in facts:
            db.add(row)
        items = {row.item_number for row in facts}
        for item in items:
            for unit, begin, finish in (("CS", BEGINNING, change), ("EA", change, None)):
                db.add(AnalyticsLookupValue(
                    customer_code=CC, company=None, lookup="item description", key=item,
                    attribute="basic_uom", value=unit, valid_from=begin, valid_to=finish,
                    first_seen_at=begin, last_seen_at=begin))
        await db.commit()
        await api.create_settlement(body=SETTLEMENT, backfill=True, customer=CC, db=db)


async def test_r7_a_unit_change_in_a_two_warehouse_scope_keeps_each_warehouse_once():
    brighton = fact(CC, 0, 10, 12, rep="SALT-B", item="item-SALT")
    london = fact(CC, 60, 10, 13, rep="SALT-L", item="item-SALT")
    london.warehouse = "LON"
    await _plant_salt_change([brighton, london])
    report = await build(CC, start=T0 - timedelta(hours=1), end=T0 + timedelta(hours=2),
                         places=((None, "BRI"), (None, "LON")))
    assert report.lines_in_full == 2
    assert report.units_over == {"CS": Decimal(2), "EA": Decimal(3)}
    await wipe_analytics(CC)


async def test_r7_a_bulk_unit_change_costs_one_extra_read_per_place_and_day(monkeypatch):
    from app.services.report_builders import fill_rate as module

    facts = [fact(CC, minute, 10, 10, rep=f"I{n}-{minute}", item=f"item-{n}")
             for n in range(20) for minute in (0, 60)]
    await _plant_salt_change(facts)
    reads = []
    real = module.settle_reads.grouped_at

    async def counting(*args, **kwargs):
        reads.append(kwargs.get("group_by"))
        return await real(*args, **kwargs)

    monkeypatch.setattr(module.settle_reads, "grouped_at", counting)
    report = await build(CC, start=T0 - timedelta(hours=1), end=T0 + timedelta(hours=2))
    # one read in all: the unit is taken at each line's time in the database (fourth review)
    assert len(reads) == 1
    assert report.units_expected == {"CS": Decimal(200), "EA": Decimal(200)}
    await wipe_analytics(CC)


def test_r8_a_cut_list_of_all_lines_is_held_to_the_short_lines_shares():
    from app.services.source_adapters.canonical import rows_problems

    record = _report(("1", "1", "EA"), ("10", "1", "EA"), ("10", "1", "EA")).to_record()
    claims_more = [{"key": "L2", "company": None, "warehouse": "BRI",
                    "at": "2026-12-21T09:00:00+00:00", "expected": "10", "picked": "9",
                    "unit": "EA"}]
    problems = rows_problems(claims_more, 3, record, "all", 1, places=((None, "BRI"),),
                             start=DAY[0], end=DAY[1])
    assert any("line_share_sum" in problem for problem in problems)


# ---- Codex's fourth review of chunk 419 ----

async def test_r9_a_month_of_many_items_and_one_unit_change_is_one_read_and_exact(monkeypatch):
    from app.services.report_builders import fill_rate as module

    # 40 items picked in full on each of 30 days, and salt changing from CS to EA on day 15:
    # one grouped read, every line counted once, salt split exactly at its change
    await wipe_analytics(CC)
    await register_analytics_tenant(CC)
    change = T0 + timedelta(days=14, minutes=30)
    async with async_session() as db:
        for day in range(30):
            for n in range(40):
                db.add(fact(CC, day * 1440 + n, 10, 10, rep=f"I{n}-{day}", item=f"item-{n}"))
            db.add(fact(CC, day * 1440 + 50, 10, 12, rep=f"SALT-{day}", item="item-SALT"))
        for unit, begin, finish in (("CS", BEGINNING, change), ("EA", change, None)):
            db.add(AnalyticsLookupValue(
                customer_code=CC, company=None, lookup="item description", key="item-SALT",
                attribute="basic_uom", value=unit, valid_from=begin, valid_to=finish,
                first_seen_at=begin, last_seen_at=begin))
        await db.commit()
        await api.create_settlement(body=SETTLEMENT, backfill=True, customer=CC, db=db)
    reads = []
    real = module.settle_reads.grouped_at

    async def counting(*args, **kwargs):
        reads.append(kwargs.get("group_by"))
        return await real(*args, **kwargs)

    monkeypatch.setattr(module.settle_reads, "grouped_at", counting)
    report = await build(CC, start=T0 - timedelta(hours=1), end=T0 + timedelta(days=30))
    assert len(reads) == 1 and report.lines_in_full == 30 * 41
    # salt is picked at 00:50 each day: days 0-13 before the change (14 x 2 CS over), days
    # 14-29 after it (16 x 2 EA over)
    assert report.units_over == {"CS": Decimal(28), "EA": Decimal(32)}
    await wipe_analytics(CC)
