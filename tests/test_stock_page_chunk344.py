"""Chunk 344: the Stock page's row, mirrored per site for the Teams tab.

The page shows what the handheld stream can prove in units, in groups that are never netted:
unresolved shortages, unresolved overages, recording errors, posted count adjustments, recorded
waste, and missing or late records. It holds no pounds and no sample figures: those are the tab's
own marked placeholders (plan 2026-12-15_20-44_stock-page-live-views-and-ledger-placeholders).

Pinned here
-----------
    sessions   a lot counted twice in one session keeps its first figures beside its latest
    recount    a gap the recount cleared is a recording error, never a shortage (live, 14 Dec 2026)
    wrong lot  a location whose lots disagree but whose total agrees is a recording error
    posted     a gap the system later took as its balance is a posted adjustment
    loads      a package picked a day ago with no load scan is late; one picked an hour ago is not
    units      quantities are added per unit and never across units
    agree      the page's latest session is the stock agent's, so Issues and Stock cannot disagree
    row        the worked example of 14 Dec, read from facts, lands in the right groups
"""
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import delete

from app.config.database import async_session
from app.persistence.models.analytics_fact import AnalyticsFact
from app.persistence.models.customer import Customer
from app.services.advisories.agents import stock as stock_agent
from app.services.teams import stock_page, stock_stats as ss
from app.services.teams.sites import Site

CC = "test_c344"
TZ = ZoneInfo("Europe/London")
NOW = datetime(2026, 12, 14, 18, 0, tzinfo=timezone.utc)


def at(hour: int, minute: int = 0, *, day: int = 14) -> datetime:
    return datetime(2026, 12, day, hour, minute, tzinfo=timezone.utc)


def gap_of_two(counted: Decimal, balance: Decimal) -> bool:
    return abs(counted - balance) >= 2


# ------------------------------------------------------------------ pure: sessions and events

YOGHURT = [
    (at(13, 1), "543", "L-OLD", "15", "34", "COUNTER1"),
    (at(13, 1), "543", "L-NEW", "0", "36", "COUNTER1"),
    (at(13, 25), "543", "L-OLD", "34", "34", "COUNTER1"),
    (at(13, 25), "543", "L-NEW", "36", "36", "COUNTER1"),
]


def test_a_lot_counted_twice_in_a_session_keeps_its_first_figures_beside_its_latest():
    (session,) = ss.place_sessions(YOGHURT)
    assert (session["counted"], session["balance"]) == (Decimal("70"), Decimal("70"))
    assert (session["first_counted"], session["first_balance"]) == (Decimal("15"), Decimal("70"))
    assert session["first_at"] == at(13, 1) and session["at"] == at(13, 25) and session["lots"] == 2


def test_a_gap_the_recount_cleared_is_a_recording_error_never_a_shortage():
    events = ss.place_events(ss.place_sessions(YOGHURT), gap_of_two)
    assert [(e["group"], e["reason"]) for e in events] == [("recording_error", "cleared_by_recount")]
    assert events[0]["first_gap"] == Decimal("-55") and events[0]["minutes"] == 24


def test_a_gap_the_recount_repeats_is_a_shortage_confirmed_by_recount():
    lines = [(at(9), "541", "L1", "10", "30", "A"), (at(9, 30), "541", "L1", "10", "30", "B")]
    (event,) = ss.place_events(ss.place_sessions(lines), gap_of_two)
    assert (event["group"], event["gap"], event["is_recounted"]) == ("shortage", Decimal("-20"), True)


def test_more_counted_than_the_system_holds_is_an_overage():
    (event,) = ss.place_events(ss.place_sessions([(at(9), "541", "L1", "54", "33", "A")]), gap_of_two)
    assert (event["group"], event["gap"], event["is_recounted"]) == ("overage", Decimal("21"), False)


def test_lots_that_disagree_while_the_total_agrees_are_a_wrong_lot_recording_error():
    lines = [(at(9), "541", "L1", "0", "7", "A"), (at(9), "541", "L2", "47", "40", "A")]
    (event,) = ss.place_events(ss.place_sessions(lines), gap_of_two)
    assert (event["group"], event["reason"]) == ("recording_error", "wrong_lot")


def test_lots_all_a_little_short_are_not_a_wrong_lot_because_nothing_holds_what_they_lack():
    # live, 15 Dec 2026: cabbage at M02A, 90.9 of 100 over two lots, was listed as "the total agrees"
    lines = [(at(9), "541", "L1", "45", "50", "A"), (at(9), "541", "L2", "45.9", "50", "A")]
    assert ss.place_events(ss.place_sessions(lines), lambda c, b: abs(c - b) >= 2 and abs(c - b) / b >= Decimal("0.1")) == []


def test_a_gap_the_system_later_took_as_its_balance_is_a_posted_adjustment():
    lines = [(at(9, day=13), "540", "L1", "10", "30", "A"), (at(9), "541", "L1", "10", "10", "B")]
    (event,) = ss.place_events(ss.place_sessions(lines), gap_of_two)
    assert (event["group"], event["gap"], event["posted_by"]) == ("posted", Decimal("-20"), at(9))


def test_a_count_that_agrees_raises_nothing():
    assert ss.place_events(ss.place_sessions([(at(9), "541", "L1", "30", "30", "A")]), gap_of_two) == []


def test_the_latest_session_is_the_stock_agents_so_the_two_pages_cannot_disagree():
    lines = [(at(9, day=12), "540", "L1", "7", "21", "A"), (at(12), "541", "L1", "0", "7", "A"),
             (at(12, 5), "541", "L2", "28", "40", "A"), (at(12, 9), "541", "L1", "1", "7", "A")]
    agent = stock_agent._session_total([line[:5] for line in lines])
    latest = ss.place_sessions(lines)[-1]
    assert (stock_agent.plain(latest["counted"]), stock_agent.plain(latest["balance"]), latest["lots"]) == (
        agent["counted"], agent["balance"], agent["lots"])


# ------------------------------------------------------------------ pure: count-to-count tie-out

def _pair(first: tuple, second: tuple, moves: list[dict]) -> dict:
    sessions = ss.place_sessions([(at(9, day=13), "540", "L1", *first, "A"), (at(9), "541", "L1", *second, "B")])
    (pair,) = ss.tie_outs(sessions, moves)
    return pair


MOVES = [{"at": at(10, day=13), "what": "picked", "quantity": "6"}, {"at": at(11, day=13), "what": "moved in", "quantity": "12"},
         {"at": at(12), "what": "picked", "quantity": "99"}]  # the last one is after the second count


def test_two_counts_tie_when_the_movements_between_them_explain_the_change():
    pair = _pair(("30", "30"), ("36", "36"), MOVES)
    assert (pair["is_tie"], pair["moved"], pair["expected"], pair["unexplained"]) == (True, Decimal("6"), Decimal("36"), Decimal("0"))


def test_a_change_no_movement_explains_is_the_unexplained_amount():
    pair = _pair(("30", "30"), ("30", "30"), MOVES)
    assert (pair["is_tie"], pair["expected"], pair["system_now"], pair["unexplained"]) == (False, Decimal("36"), Decimal("30"), Decimal("-6"))


def test_a_gap_ties_whether_or_not_the_first_count_was_posted():
    # the count of 10 was posted: the system went from 30 to 10 ; or it was not: the system still says 30
    assert _pair(("10", "30"), ("10", "10"), [])["basis"] == "count"
    assert _pair(("10", "30"), ("30", "30"), [])["basis"] == "balance"
    assert _pair(("10", "30"), ("22", "22"), [])["is_tie"] is False


def test_a_receipt_between_two_counts_is_set_aside_because_it_is_in_purchase_units():
    # a receipt is in cases while the balance may be in each, so its quantity cannot be added here
    pair = _pair(("30", "30"), ("150", "150"), [{"at": at(10, day=13), "what": "received", "quantity": "10"}])
    assert (pair["has_receipt"], pair["is_tie"], pair["moved"]) == (True, False, Decimal("0"))


def test_a_pair_is_judged_only_when_movements_were_read_from_its_first_count_on():
    sessions = ss.place_sessions([(at(9, day=13), "540", "L1", "30", "30", "A"), (at(9), "541", "L1", "36", "36", "B")])
    assert ss.tie_outs(sessions, MOVES, covered_from=at(12, day=13)) == []
    assert len(ss.tie_outs(sessions, MOVES, covered_from=at(9, day=13))) == 1


# ------------------------------------------------------------------ pure: loads and units

def test_a_package_picked_a_day_ago_with_no_load_scan_is_late_and_a_fresh_one_is_not():
    picks = [{"package": "P1", "delivery": "D1", "at": NOW - timedelta(hours=30), "staging": "BRI06-P"},
             {"package": "P1", "delivery": "D1", "at": NOW - timedelta(hours=29), "staging": "BRI06-P"},
             {"package": "P2", "delivery": "D1", "at": NOW - timedelta(hours=30), "staging": "BRI06-P"},
             {"package": "P3", "delivery": "D2", "at": NOW - timedelta(hours=1), "staging": "BRI08-P"},
             {"package": "", "delivery": "D2", "at": NOW - timedelta(hours=1), "staging": "BRI08-P"}]
    gaps = ss.load_gaps(picks, {(None, "P2")}, NOW, late_hours=24)
    assert (gaps["picked"], gaps["loaded"], gaps["not_loaded"], gaps["no_package_lines"]) == (3, 1, 2, 1)
    assert [(late["package"], late["lines"], late["hours"]) for late in gaps["late"]] == [("P1", 2, 29)]


def test_quantities_are_added_per_unit_and_never_across_units():
    totals = ss.unit_totals([("EA", "3"), ("KG", "1.5"), ("EA", "4"), (None, "2"), ("KG", "x")])
    assert totals == {"EA": "7", "KG": "1.5", "unknown": "2"}


# ------------------------------------------------------------------ the row, read from facts

def _fact(method: str, when: datetime, item: str | None = "100647", *, lot: str | None = None, quantity=None,
          from_location=None, to_location=None, delivery=None, classification=None, status="success",
          **attributes) -> AnalyticsFact:
    return AnalyticsFact(
        id=uuid.uuid4(), customer_code=CC, source_transaction_id=uuid.uuid4(), source_started_at=when,
        source_version_hash=uuid.uuid4().hex[:8], revision=1, event_time=when,
        business_date=when.astimezone(TZ).date(), method=method, status=status, company="915", warehouse="BRI",
        item_number=item, lot_number=lot, quantity=quantity, from_location=from_location, to_location=to_location,
        delivery_number=delivery, quantity_classification=classification, user_name="COUNTER1", created_at=when,
        attributes={k: v for k, v in attributes.items() if v is not None})


def _count(when, lot, counted, balance, *, item="100647", location="A01B", number="543") -> AnalyticsFact:
    return _fact("ReportCount", when, item, lot=lot, Location=location, LotNumber=lot, CountedQuantity=counted,
                 BalanceQuantity=balance, InventoryNumber=number, EmployeeName="A Counter")


def _pick(when, package, *, delivery="35954", quantity="1", expected="1", item="100647") -> AnalyticsFact:
    return _fact("ConfirmPickLine", when, item, lot="L-OLD", quantity=Decimal(quantity), from_location="A01B",
                 to_location="BRI06-P", delivery=delivery, classification="pick", PackageNumber=package,
                 ExpectedQuantity=expected, QuantityPicked=quantity)


async def _wipe() -> None:
    async with async_session() as db:
        await db.execute(delete(AnalyticsFact).where(AnalyticsFact.customer_code == CC))
        await db.execute(delete(Customer).where(Customer.customer_code == CC))
        await db.commit()


@pytest.fixture
async def facts():
    await _wipe()
    async with async_session() as db:
        db.add(Customer(customer_code=CC, display_name="C344", timezone="Europe/London"))
        db.add_all([
            # the worked example: a miscount of 55 that the recount cleared 24 minutes later
            _pick(at(0, 54), "PK1"),
            _fact("ReceiptPO", at(5), Location="JIT", Quantity="36", PurchaseOrderUoM="EA"),
            _fact("StockMove", at(8, 33), lot="L-NEW", to_location="A01B", Location="JIT", Quantity="36"),
            _count(at(13, 1), "L-OLD", "15", "34"), _count(at(13, 1), "L-NEW", "0", "36"),
            _count(at(13, 25), "L-OLD", "34", "34"), _count(at(13, 25), "L-NEW", "36", "36"),
            _fact("GetSummarisedBalanceDetails", at(16, 26), Location="A01B",
                  **{"resp.QuantityOnHand": "70.0", "resp.StockZone": "CH"}),
            # a real shortage and a real overage at other locations
            _count(at(11), "L1", "10", "30", item="200", location="K03C", number="541"),
            _count(at(11, 5), "L1", "54", "33", item="201", location="H01B", number="541"),
            # a package picked 40 hours ago that nobody load-scanned, and one that was
            _pick(at(2, day=13), "PK9", delivery="35001", item="200"),
            _pick(at(3, day=13), "PK8", delivery="35001", item="200"),
            _fact("LoadDeliveryPackage", at(6, day=13), None, delivery="35001", PackageNumber="PK8"),
            # waste: one to WASTE, one sent to an ordinary location through the waste screen
            _fact("StockMoveToWaste", at(10), "200", lot="L1", to_location="WASTE", Location="K03C", Quantity="4"),
            _fact("StockMoveToWaste", at(10, 5), "201", lot="L1", to_location="K03A", Location="H01B", Quantity="74"),
            # refused and attempted calls move no stock
            _fact("StockMoveToWaste", at(10, 6), "200", lot="L1", to_location="WASTE", Location="K03C",
                  Quantity="9", status="error"),
        ])
        await db.commit()
    yield
    await _wipe()


async def _row(site: Site | None = None) -> dict:
    async with async_session() as db:
        return await stock_page.compute(db, CC, site, now=NOW)


async def test_the_worked_example_lands_in_recording_errors_and_not_in_shortages(facts):
    row = await _row(Site("BRI", "Brighton"))
    queue = row["queue"]
    assert [(e["item"], e["location"], e["reason"]) for e in queue["recording_errors"]] == [
        ("100647", "A01B", "cleared_by_recount")]
    assert [(e["item"], e["gap"]) for e in queue["shortages"]] == [("200", "-20")]
    assert [(e["item"], e["gap"]) for e in queue["overages"]] == [("201", "21")]
    assert row["queue_totals"] == {"shortages": 1, "overages": 1, "recording_errors": 1, "posted": 0,
                                   "waste": 2, "late": 1}


async def test_an_exception_carries_its_movement_trail_and_its_next_check(facts):
    row = await _row(Site("BRI", "Brighton"))
    (cleared,) = row["queue"]["recording_errors"]
    assert [(t["what"], t["quantity"]) for t in cleared["trail"]] == [("picked", "1"), ("moved in", "36")]
    assert cleared["next_check"].startswith("No action")
    (short,) = row["queue"]["shortages"]
    assert short["next_check"].startswith("Recount") and short["expected"] == "30" and short["counted"] == "10"


async def test_the_tiles_count_in_units_and_keep_refused_calls_out(facts):
    row = await _row(Site("BRI", "Brighton"))
    week = row["windows"]["week"]["tiles"]
    assert week["counts"] == {"places": 3, "agree": 1, "short": 1, "over": 1}
    assert week["packages"] == {"picked": 3, "loaded": 1, "not_loaded": 2, "no_package_lines": 0}
    assert week["waste"] == {"lines": 2, "units": {"unknown": "78"}}
    assert week["received"] == {"lines": 1, "units": {"EA": "36"}}
    assert row["windows"]["today"]["tiles"]["packages"]["picked"] == 1
    assert "pounds" not in str(row).lower() and "sample" not in str(row).lower()


async def test_a_late_package_names_where_to_look_and_waste_to_a_shelf_is_flagged(facts):
    row = await _row(Site("BRI", "Brighton"))
    (late,) = row["queue"]["late"]
    assert (late["package"], late["delivery"], late["staging"], late["hours"]) == ("PK9", "35001", "BRI06-P", 40)
    flagged = [w for w in row["queue"]["waste"] if w["is_to_ordinary_location"]]
    assert [(w["item"], w["to_location"], w["quantity"]) for w in flagged] == [("201", "K03A", "74")]


async def test_the_locations_show_the_last_sighting_and_its_age(facts):
    row = await _row(Site("BRI", "Brighton"))
    (location,) = row["locations"]
    assert (location["location"], location["stock_zone"], location["items_seen"]) == ("A01B", "CH", 1)
    assert location["items"][0]["on_hand"] == "70" and row["cutoff"] == at(16, 26).astimezone(TZ).isoformat()


async def test_a_location_looked_at_but_not_counted_is_listed_for_a_count(facts):
    async with async_session() as db:
        db.add(_fact("GetSummarisedBalanceDetails", at(15), "300", Location="Z09Z",
                     **{"resp.QuantityOnHand": "5", "resp.StockZone": "ZZ"}))
        await db.commit()
    row = await _row(Site("BRI", "Brighton"))
    coverage = row["investigate"]["not_counted"]
    assert coverage["total"] == 1 and [(r["location"], r["stock_zone"]) for r in coverage["rows"]] == [("Z09Z", "ZZ")]
    assert coverage["counted_locations"] == 3


async def test_counts_a_day_apart_that_no_movement_explains_are_listed_to_investigate(facts):
    async with async_session() as db:
        db.add_all([_count(at(9, day=12), "L1", "40", "40", item="500", location="B02B", number="530"),
                    _fact("StockMove", at(10, day=12), "500", lot="L1", to_location="B02B", Location="JIT", Quantity="10"),
                    _count(at(9, day=13), "L1", "44", "44", item="500", location="B02B", number="535")])
        await db.commit()
    tie_out = (await _row(Site("BRI", "Brighton")))["investigate"]["tie_out"]
    assert (tie_out["pairs"], tie_out["ties"], tie_out["with_receipt"]) == (1, 0, 0)
    (pair,) = tie_out["rows"]
    assert (pair["item"], pair["location"], pair["expected"], pair["system_now"], pair["unexplained"]) == (
        "500", "B02B", "50", "44", "-6")


async def test_a_pair_that_starts_before_the_movements_were_read_is_not_judged(facts):
    # live, 15 Dec 2026: counts are read 2 days further back than movements, so a pair that began in
    # those 2 days lost its movements and read as unexplained (646 of 2,220 pairs, half of them "open")
    async with async_session() as db:
        db.add_all([_count(at(9, day=6), "L1", "40", "40", item="600", location="C03C", number="520"),
                    _fact("StockMove", at(10, day=6), "600", lot="L1", to_location="C03C", Location="JIT", Quantity="10"),
                    _count(at(9, day=8), "L1", "50", "50", item="600", location="C03C", number="525")])
        await db.commit()
    tie_out = (await _row(Site("BRI", "Brighton")))["investigate"]["tie_out"]
    assert (tie_out["pairs"], tie_out["open"], tie_out["rows"]) == (0, 0, [])


async def test_another_site_sees_none_of_brightons_stock(facts):
    row = await _row(Site("LON", "London"))
    assert row["queue_totals"] == {"shortages": 0, "overages": 0, "recording_errors": 0, "posted": 0,
                                   "waste": 0, "late": 0}
    assert row["locations"] == [] and row["cutoff"] is None


def test_a_late_package_is_looked_for_where_its_last_pick_put_it():
    # third review, 16 Dec 2026: the lane of the first pick was kept after a later pick used another
    picks = [{"package": "P1", "delivery": "35001", "at": at(1, day=13), "staging": "LANE-OLD"},
             {"package": "P1", "delivery": "35001", "at": at(4, day=13), "staging": "LANE-NEW"}]
    (late,) = ss.load_gaps(picks, set(), NOW, late_hours=24)["late"]
    assert (late["staging"], late["lines"], late["at"]) == ("LANE-NEW", 2, at(4, day=13))
