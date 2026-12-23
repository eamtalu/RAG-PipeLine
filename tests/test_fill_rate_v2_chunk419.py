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
