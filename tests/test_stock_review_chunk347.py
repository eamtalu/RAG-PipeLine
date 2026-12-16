"""Chunk 347: four faults a code review reproduced on the Stock row (16 Dec 2026).

    posted     a balance that fell because stock was picked is not a posted count adjustment
    sites      on the all-sites row, two warehouses' readings of one location code stay apart:
               the locations, the movement trail and the count pairs
    fit        a row too big for the store gives up its late packages first, and only then the
               shortages a supervisor acts on
"""

from decimal import Decimal

from app.config.database import async_session
from app.services.teams import stock_page, stock_stats as ss
from tests.test_stock_page_chunk344 import _count, _fact, _pick, _row, at, facts  # noqa: F401


def _gap(counted: Decimal, balance: Decimal) -> bool:
    return counted != balance


def _two_counts(second: tuple) -> list[dict]:
    return ss.place_sessions([(at(9, day=13), "540", "L1", "10", "30", "A"), (at(9), "541", "L1", *second, "B")])


PICK_OF_20 = [{"at": at(12, day=13), "what": "picked", "quantity": "20"}]


def test_a_balance_that_fell_because_stock_was_picked_is_not_a_posted_adjustment():
    # counted 10 of 30, then 20 picked: the system's own 30 - 20 = 10 explains today's balance
    assert ss.place_events(_two_counts(("10", "10")), _gap, PICK_OF_20) == []


def test_a_count_the_system_took_is_still_posted_with_or_without_movements_after_it():
    (plain,) = ss.place_events(_two_counts(("10", "10")), _gap, [])
    assert (plain["group"], plain["counted"], plain["balance"]) == ("posted", Decimal("10"), Decimal("30"))
    # the count of 10 was taken, then 4 were picked: the system holds 6
    (picked,) = ss.place_events(_two_counts(("6", "6")), _gap, [{"at": at(12, day=13), "what": "picked", "quantity": "4"}])
    assert picked["group"] == "posted"


def test_a_count_from_before_the_movements_were_read_is_not_called_posted():
    assert ss.place_events(_two_counts(("10", "10")), _gap, [], covered_from=at(12, day=13)) == []


async def test_the_row_does_not_list_a_pick_as_a_posted_adjustment(facts):  # noqa: F811
    async with async_session() as db:
        db.add_all([_count(at(9, day=13), "L1", "10", "30", item="700", location="D01D", number="560"),
                    _pick(at(12, day=13), "PK70", item="700", quantity="20", expected="20"),
                    _count(at(9), "L1", "10", "10", item="700", location="D01D", number="561")])
        await db.commit()
    async with async_session() as db:
        pick = (await db.execute(stock_page.select(stock_page.AnalyticsFact).where(
            stock_page.AnalyticsFact.customer_code == "test_c344", stock_page.AnalyticsFact.item_number == "700",
            stock_page.AnalyticsFact.method == "ConfirmPickLine"))).scalar_one()
        pick.from_location = "D01D"
        await db.commit()
    row = await _row()
    assert [e["item"] for e in row["queue"]["posted"]] == []


def _london(fact):
    fact.warehouse = "LON"
    return fact


async def test_two_warehouses_readings_of_one_location_code_stay_apart_on_the_all_sites_row(facts):  # noqa: F811
    async with async_session() as db:
        db.add_all([
            _london(_fact("GetSummarisedBalanceDetails", at(16, 30), Location="A01B",
                          **{"resp.QuantityOnHand": "5", "resp.StockZone": "LZ"})),
            # London picks item 200 from its own K03C: nothing to do with Brighton's shortage there
            _london(_pick(at(9, 30), "PKL", item="200", quantity="7", expected="7")),
        ])
        await db.commit()
    async with async_session() as db:
        pick = (await db.execute(stock_page.select(stock_page.AnalyticsFact).where(
            stock_page.AnalyticsFact.customer_code == "test_c344", stock_page.AnalyticsFact.warehouse == "LON",
            stock_page.AnalyticsFact.method == "ConfirmPickLine"))).scalar_one()
        pick.from_location = "K03C"
        await db.commit()
    row = await _row()
    seen = {(place["site_id"], place["location"]): place for place in row["locations"]}
    assert seen[("BRI", "A01B")]["items"][0]["on_hand"] == "70" and seen[("LON", "A01B")]["items"][0]["on_hand"] == "5"
    assert (seen[("BRI", "A01B")]["stock_zone"], seen[("LON", "A01B")]["stock_zone"]) == ("CH", "LZ")
    (shortage,) = row["queue"]["shortages"]
    assert (shortage["site_id"], shortage["location"]) == ("BRI", "K03C")
    # Brighton's own waste of 4 is there; London's pick of 7 from its K03C is not
    assert [(line["what"], line["quantity"]) for line in shortage["trail"]] == [("wasted", "4")]
    (wrong,) = row["queue"]["recording_errors"]
    assert wrong["zone"] == "CH"  # Brighton's A01B keeps Brighton's zone


async def test_a_place_counted_in_one_warehouse_is_still_uncounted_in_another(facts):  # noqa: F811
    async with async_session() as db:
        db.add(_london(_fact("GetSummarisedBalanceDetails", at(16, 30), Location="A01B",
                             **{"resp.QuantityOnHand": "5", "resp.StockZone": "LZ"})))
        await db.commit()
    uncounted = (await _row())["investigate"]["not_counted"]["rows"]
    assert [(place["site_id"], place["location"]) for place in uncounted] == [("LON", "A01B")]


def _big(rows: int) -> list[dict]:
    return [{"key": f"k{n}", "text": "x" * 200} for n in range(rows)]


def test_a_row_too_big_gives_up_late_packages_before_the_shortages():
    row = {"queue": {"shortages": _big(100), "late": _big(600)}, "locations": [], "investigate": {}}
    fitted = stock_page.fit(row, max_bytes=60_000)
    assert len(fitted["queue"]["shortages"]) == 100
    assert len(fitted["queue"]["late"]) == 100
    assert fitted["trimmed"] == ["late packages cut to 100 rows"]


def test_a_row_still_too_big_cuts_every_long_list_and_says_so():
    row = {"queue": {"shortages": _big(100), "late": _big(600)}, "locations": _big(200), "investigate": {"tie_out": {"rows": _big(50)}}}
    fitted = stock_page.fit(row, max_bytes=30_000)
    assert [len(fitted["queue"]["shortages"]), len(fitted["queue"]["late"]), len(fitted["locations"])] == [25, 25, 25]
    assert fitted["trimmed"] == ["long lists cut to 25 rows"]
