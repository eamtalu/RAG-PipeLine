"""Chunk 430: the Floor keeps the nights before last night (edge step 190).

A delivery number typed on the Floor opens its delivery for the past ten days. So each night before
last night is mirrored as a pair of rows that stands on its own, beside a list of every kept night
with the deliveries the page lists in it. Those nights are kept by a loop of their own, so the
pass of tonight and last night never waits for them, and its five rows stay as they were.
"""
from datetime import date, datetime, timedelta

import pytest

from app.config.database import async_session
from app.persistence.models.analytics_at_risk import AnalyticsAtRiskDelivery
from app.persistence.models.analytics_tenant_state import AnalyticsTenantState
from app.services.floor import earlier_nights, rows
from app.services.floor import reader as floor_reader
from app.services.floor.night import DAY, Night, nights_before
from app.services.floor.scans import Scan
from app.services.floor.stock_ledger import ledger
from app.services.teams import floor_nights, floor_page
from app.services.teams.mirror import ChangeTracker, InMemoryMirrorWriter
from app.services.teams.sites import company_reader
from app.settings import settings
from tests.test_floor_page_chunk426 import ALPHA, FLOORS, NOW, START, _answer, _balance, _events, _pick, _rows, _scan, _store
from tests.test_floor_page_chunk426 import nothing_left_behind  # noqa: F401
from tests.test_floor_rules_chunk426 import NIGHT, UTC, _Delivery
from tests.test_sweeps_company_chunk286 import CC, clean  # noqa: F401

#: The two nights before last night when three earlier nights are kept, seen from NOW.
DAY_15, DAY_14 = "2026-12-15", "2026-12-14"
#: The night of the 15th, noon to noon in a zone without a clock change.
NIGHT_15 = Night(START - 2 * DAY, START - DAY)
LIST_LINE = {"RIDI": "90001", "PLSX": "1", "RIDN": "o1", "RIDL": "1", "RIDX": "0", "ITNO": "10", "TRQT": "5.000",
             "STAT": "40", "WHSL": "A01A", "UNMS": "EA"}


@pytest.fixture(autouse=True)
async def data_up_to_now():
    """The analytics have folded everything up to NOW, so a night is known as far as it goes."""
    async with async_session() as db:
        db.add(AnalyticsTenantState(customer_code=CC, analytics_watermark=NOW, revision=1))
        await db.commit()
    yield
    async with async_session() as db:
        await db.execute(AnalyticsTenantState.__table__.delete().where(AnalyticsTenantState.customer_code == CC))
        await db.commit()


@pytest.fixture(autouse=True)
def three_earlier(monkeypatch):
    """Three nights before tonight are kept: last night, the 15th and the 14th."""
    monkeypatch.setattr(settings, "teams_floor_earlier_nights", 3)
    monkeypatch.setattr(floor_nights, "_MEMORIES", {})


def _night(name: str) -> str:
    return f"site_floor_night:{name}"


def _orders(name: str) -> str:
    return f"site_floor_night_orders:{name}"


def _without_time(built: dict) -> dict:
    return {name: {key: value for key, value in row.items() if key != "as_of"} for name, row in built.items()}


def _due(number: str, customer: str = "Corner Cafe") -> AnalyticsAtRiskDelivery:
    return AnalyticsAtRiskDelivery(
        customer_code=CC, delivery_number=number, departure_date=date(2026, 12, 18), departure_at=NOW + timedelta(hours=2),
        route="LANE1", customer_name=customer, company="701", warehouse="AAA", lines_expected=7, tier="none",
        rule_version="v3", last_evaluated_at=NOW, tier_history=[])


# ---- which nights --------------------------------------------------------------------------------

def test_the_kept_nights_are_named_newest_first_and_an_older_one_by_the_day_it_starts_on():
    nights = rows.nights_at(NOW, UTC, earlier=3)

    assert list(nights) == ["tonight", "last", DAY_15, DAY_14]
    assert [night.end for night in list(nights.values())[1:]] == [night.start for night in list(nights.values())[:-1]]
    assert rows.nights_at(NOW, UTC) == dict(list(nights.items())[:2]), "two nights unless more are asked for"


def test_the_nights_before_a_night_are_counted_night_by_night():
    noon = DAY // 2
    assert nights_before(Night(3 * DAY + noon, 4 * DAY + noon), UTC, 2) == [
        Night(DAY + noon, 2 * DAY + noon), Night(2 * DAY + noon, 3 * DAY + noon)]


# ---- one night before last night -----------------------------------------------------------------

def _row_of(scans: list[Scan], deliveries: list, *, read_to: int | None = NIGHT.end) -> dict:
    as_of = datetime.fromtimestamp(read_to, UTC) if read_to is not None else None
    return rows.night_row(rows.FloorReadings(scans, []), NIGHT, deliveries, data_as_of=as_of)


def test_a_night_before_last_night_stands_on_its_own():
    night = NIGHT_15
    scans = [Scan(night.start - 90_000, "pick", "B02A", "11", 1), Scan(night.start - 3600, "pick", "A01A", "10", 1),
             Scan(night.start + 5, "pick", "A01A", "10", 1, who="Ann Reed", delivery="1"),
             Scan(night.end + 5, "pick", "C03A", "12", 1)]
    row = earlier_nights.night_row(rows.FloorReadings(scans, []), night, [_Delivery("1", night.end)], zone=UTC,
                                   data_as_of=datetime.fromtimestamp(night.end + 999, UTC))

    assert [event[0] for event in row["events"]] == [5] and list(row["deliveries"]) == ["1"]
    assert row["data_as_of"] == datetime.fromtimestamp(night.end, UTC).isoformat(), "a night is known to its end"
    assert [place[0] for place in row["known"]["places"]] == ["A01A", "B02A"], "what was picked before it, not after"
    assert [one["start"] for one in row["known"]["earlier"]] == [night.start - 2 * DAY, night.start - DAY]
    assert row["known"]["incomplete"] is False


def test_a_finished_row_names_the_items_it_mentions_and_no_other():
    scans = [Scan(NIGHT_15.start - 3600, "pick", "A01A", "10", 1), Scan(NIGHT_15.start + 5, "pick", "A01A", "11", 1)]
    row = earlier_nights.night_row(rows.FloorReadings(scans, []), NIGHT_15, [], zone=UTC, data_as_of=None)

    assert earlier_nights.finished_night(row, {"10": "ALE PALE _2ltr", "99": "Never here"})["items"] == {
        "10": "Ale pale, 2ltr", "11": "Item 11"}
    orders = {"start": NIGHT.start, "stock": [["A01A", "12", [0, 4]]], "lines": [["1", "13", "A01A", [], "EA", 0, []]],
              "lists": [], "incomplete": False}
    assert earlier_nights.finished_orders(orders, {"12": "Rum"})["items"] == {"12": "Rum", "13": "Item 13"}


def test_a_night_too_large_gives_up_its_quietest_places_and_keeps_every_scan():
    places = [[f"P{n}", n, None, None, [], [[str(n), n]]] for n in range(4000)]
    row = {"start": NIGHT.start, "fields": ["at", "kind", "place", "item"], "shared": ["kind", "place", "item"],
           "words": ["pick", "A01A", "7"], "events": [[5, 0, 1, 2]],
           "known": {"places": places, "earlier": [{"start": 1, "picks": [1] * 144}], "incomplete": False}}
    names = {str(n): "A long name of an item" for n in range(4000)} | {"7": "Seven"}
    cut = earlier_nights.finished_night(row, names, max_bytes=60_000)

    assert rows.size_of(cut) <= 60_000 and cut["known"]["incomplete"] is True
    assert cut["known"]["places"][0][0] == "P3999", "the busiest places stay"
    assert set(cut["items"]) == {"7"} | {item for place in cut["known"]["places"] for item, _ in place[5]}
    assert cut["events"] == row["events"] and row["known"]["incomplete"] is False, "the row given is left as it was"


def test_a_night_whose_scans_alone_fill_the_row_keeps_them_and_says_what_is_missing():
    row = {"start": NIGHT.start, "fields": ["at", "kind", "place", "item"], "shared": ["kind", "place", "item"],
           "words": ["pick", "A01A", "7"], "events": [[n, 0, 1, 2] for n in range(2000)],
           "known": {"places": [["A01A", 3, None, None, [], [["7", 3]]]], "earlier": [{"start": 1}], "incomplete": False}}
    room = rows.size_of({**row, "known": None}) + 60
    cut = earlier_nights.finished_night(row, {"7": "Seven"}, max_bytes=room)

    assert cut["events"] == row["events"] and rows.size_of(cut) <= room
    assert cut["known"] == {"places": [], "earlier": [], "incomplete": True} and cut["items"] == {}


# ---- which deliveries a night lists --------------------------------------------------------------

def _work(at: int, number: str, kind: str = "pick") -> Scan:
    return Scan(NIGHT.start + at, kind, "A01A", "10", 1, delivery=number)


def test_a_delivery_is_listed_when_the_page_lists_it_at_the_end_of_its_night():
    scans = [_work(5, "1"), _work(6, "2", "empty"), Scan(NIGHT.start + 7, "load", box="3/1-1", delivery="3"),
             _work(8, "9")]
    known = [_Delivery("1", NIGHT.end), _Delivery("2", NIGHT.end), _Delivery("3", NIGHT.end),
             _Delivery("4", NIGHT.end, [(NIGHT.start + 50, "watch")]),
             _Delivery("5", NIGHT.end, [(NIGHT.start + 50, "at_risk")]),
             _Delivery("6", NIGHT.end, [(NIGHT.start + 50, "at_risk"), (NIGHT.start + 90, "none")])]

    # 4 was only watched, 6 was at risk and caught up; 9 was picked although no delivery record knows it
    assert earlier_nights.listed_deliveries(_row_of(scans, known)) == ["1", "2", "3", "5", "9"]


def test_a_delivery_somebody_picked_for_is_on_the_floor_also_when_no_record_knows_it():
    # two picks and no package made yet: no record of the delivery exists, and it was still picked
    scans = [_work(5, "1"), _work(6, "2"), _work(7, "3", "empty"),
             Scan(NIGHT.start + 8, "load", box="PALLET7/1", delivery="PALLET7")]
    row = _row_of(scans, [_Delivery("1", NIGHT.end)])

    assert list(row["deliveries"]) == ["1", "2", "3"], "a box whose label only looks like a number is no delivery"
    assert row["deliveries"]["2"] == {"route": None, "customer": None, "expected": None, "departure": None, "risk": []}
    assert row["deliveries"]["2"]["risk"] is not row["deliveries"]["3"]["risk"]
    assert earlier_nights.listing_of(row).deliveries == (("1", "Corner Cafe"), ("2", None), ("3", None))


def test_what_lies_after_the_end_of_the_data_lists_nothing():
    known = [_Delivery("1", NIGHT.end), _Delivery("5", NIGHT.end, [(NIGHT.start + 50, "at_risk")])]

    assert earlier_nights.listed_deliveries(_row_of([_work(5, "1")], known, read_to=NIGHT.start + 20)) == ["1"]
    assert earlier_nights.listed_deliveries(_row_of([_work(5, "1")], known, read_to=None)) == []


def test_the_list_of_kept_nights_names_each_delivery_under_the_night_it_was_worked_in():
    nights = rows.nights_at(NOW, UTC, earlier=2)

    def row_of(night: Night, number: str) -> dict:
        scans = [Scan(night.start + 5, "pick", "A01A", "10", 1, delivery=number)]
        return rows.night_row(rows.FloorReadings(scans, []), night, [_Delivery(number, night.end)],
                              data_as_of=datetime.fromtimestamp(night.end, UTC))

    listings = {name: earlier_nights.listing_of(row_of(night, number))
                for (name, night), number in zip(nights.items(), ("1", "2", "3"))}
    assert listings["last"] == earlier_nights.Listing(True, (("2", "Corner Cafe"),))
    index = earlier_nights.deliveries_index(nights, listings)

    assert index["nights"] == [{"id": name, "start": night.start, "has_scans": True} for name, night in nights.items()]
    assert index["deliveries"] == [["3", "Corner Cafe", 2], ["2", "Corner Cafe", 1], ["1", "Corner Cafe", 0]]
    assert index["incomplete"] is False


# ---- the order of one second ---------------------------------------------------------------------

async def _read(read, hours: float = 48) -> list:
    async with async_session() as db, company_reader(db, CC, site=ALPHA, session_factory=async_session) as reader:
        return await read(reader, CC, ["AAA"], NOW - timedelta(hours=hours), NOW)


async def test_two_balances_of_one_second_count_in_the_order_of_the_log_whatever_was_stored_first():
    await _answer("GetSummarisedBalanceDetails", "LstSumQty", 30, [_balance(20)], line_number=2)
    await _answer("GetSummarisedBalanceDetails", "LstSumQty", 30, [_balance(25)], line_number=1)

    assert [answer.stock for answer in await _read(floor_reader.read_answers)] == [25, 20]
    assert (await _rows())["site_floor_orders"]["stock"] == [["A01A", "10", [0, 20]]], "the later line has the last word"


async def test_two_scans_of_one_second_come_in_the_order_their_calls_started():
    second, first = _pick(2, place="B02A"), _pick(2, place="A01A")
    first.source_started_at = first.event_time - timedelta(milliseconds=300)
    await _store(second)
    await _store(first)

    assert [scan.place for scan in await _read(floor_reader.read_scans)] == ["A01A", "B02A"]


def test_the_batches_of_one_count_stand_together_for_a_stock_nobody_knew():
    # a count sends one record for each batch: 10 and 2 of one item at one place are 12, whichever came first
    assert ledger([], [], [(60, 10, 10), (60, 2, 2)])[-1] == (60, 12)
    assert ledger([], [], [(60, 2, 2), (61, 10, 10)])[-1] == (61, 12), "the second record a second later"
    # where the stock is known each batch corrects it by its own difference, as before
    assert ledger([(50, 18)], [], [(60, 6, 6), (60, 11, 12)])[-1] == (60, 17)
    # and a later count is no batch of the first
    assert ledger([], [], [(60, 10, 10), (90, 2, 2)])[-1] == (90, 10)


# ---- what the loop of the earlier nights keeps -----------------------------------------------------

async def _keep(now=NOW) -> dict[str, floor_nights.KeptNight]:
    async with async_session() as db, company_reader(db, CC, site=ALPHA, session_factory=async_session) as reader:
        return await floor_nights.keep(reader, CC, ALPHA, now=now)


def _counted(monkeypatch) -> dict[str, int]:
    """How often an earlier night's scans and its orders were built, and what was read for them."""
    calls = {"night_row": 0, "orders_row": 0, "read_deliveries": 0, "read_scans": 0}

    def counting(name, inner):
        def around(*args, **kwargs):
            calls[name] += 1
            return inner(*args, **kwargs)
        return around

    monkeypatch.setattr(earlier_nights, "night_row", counting("night_row", earlier_nights.night_row))
    monkeypatch.setattr(rows, "orders_row", counting("orders_row", rows.orders_row))
    for name in ("read_deliveries", "read_scans"):
        monkeypatch.setattr(floor_reader, name, counting(name, getattr(floor_reader, name)))
    return calls


async def test_each_night_before_last_night_is_a_pair_of_rows_with_what_was_known_before_it():
    await _answer("GetSummarisedBalanceDetails", "LstSumQty", 80, [_balance(20)])
    await _answer("ListPickLinesByUser", "SelPickDetail", 41, [LIST_LINE])
    await _store(_scan("ConfirmPickLine", 64, place="B02A", quantity=2, delivery="80001"), _pick(40), _pick(2),
                 _due("90001"))
    built = await _keep()

    assert list(built) == [DAY_15, DAY_14], "last night and tonight are the fast pass's"
    night, orders = built[DAY_15].scans, built[DAY_15].orders
    assert built[DAY_15].night == NIGHT_15 and built[DAY_15].is_whole is True
    assert night["start"] == START - 2 * DAY and [event["place"] for event in _events(night)] == ["A01A"]
    assert [place[0] for place in night["known"]["places"]] == ["B02A"], "the pick of the night before it"
    assert night["items"] == {"10": "Item 10"} and list(night["deliveries"]) == ["90001"]
    assert orders["start"] == night["start"] and orders["items"] == {"10": "Item 10"}
    assert orders["stock"] == [["A01A", "10", [0, 20, 23 * 3600, 18]]]
    assert orders["lines"] == [["90001", "10", "A01A", [22 * 3600 + 1, 5], "EA", 22 * 3600 + 1, [23 * 3600, 2]]]
    assert [event["place"] for event in _events(built[DAY_14].scans)] == ["B02A"]


async def test_a_night_is_built_from_what_was_known_at_its_end_and_nothing_later():
    # a case size read after the night, and a name first seen after it, do not reach back into it
    await _store(_scan("ReceiptPO", 42, place=None, Location="IN", Quantity="2", PurchaseOrderUoM="CS", user="NEW1"),
                 _scan("ConfirmPickLine", 2, place="A01A", quantity=1, user="NEW1", EmployeeName="New Hand"))
    await _answer("ListItemAlternateUnitsOfMeasure", "LstItmAltUnitMs", 3, [{"ALUN": "CS", "COFA": "12"}], item="10")
    built = await _keep()

    assert [event["who"] for event in _events(built[DAY_15].scans)] == ["NEW1"]
    assert built[DAY_15].orders["stock"] == [["IN", "10", [21 * 3600, None]]], "two cases of a size not known that night"


async def test_a_night_that_is_over_is_built_once_and_kept(monkeypatch):
    await _store(_pick(64, place="B02A"), _pick(40), _pick(2))
    calls = _counted(monkeypatch)
    first = await _keep()
    assert list(first) == [DAY_15, DAY_14]
    assert (calls["night_row"], calls["orders_row"], calls["read_deliveries"]) == (2, 2, 2)
    reads = calls["read_scans"]
    # a minute later nothing is read and nothing is built: a night that is over does not change
    assert await _keep(NOW + timedelta(minutes=1)) == {}
    assert (calls["night_row"], calls["orders_row"], calls["read_deliveries"], calls["read_scans"]) == (2, 2, 2, reads)
    # and a build from nothing gives the same rows
    monkeypatch.setattr(floor_nights, "_MEMORIES", {})
    again = await _keep(NOW + timedelta(minutes=1))
    assert {name: (one.scans, one.orders) for name, one in again.items()} == {
        name: (one.scans, one.orders) for name, one in first.items()}


async def test_every_six_hours_all_are_built_again_and_a_late_line_is_found(monkeypatch):
    await _store(_pick(2))
    await _keep()
    # a line of the night of the 15th, loaded two days late
    await _store(_pick(40, place="C03A"))
    assert await _keep(NOW + timedelta(hours=5, minutes=59)) == {}
    later = await _keep(NOW + timedelta(hours=6))

    assert list(later) == [DAY_15, DAY_14]
    assert [event["place"] for event in _events(later[DAY_15].scans)] == ["C03A"] and not _events(later[DAY_14].scans)


async def test_after_noon_last_night_becomes_a_night_of_its_own_and_the_oldest_is_let_go(monkeypatch):
    await _store(_pick(40), _pick(20, place="B02A"), _pick(2))
    calls = _counted(monkeypatch)
    await _keep()
    # 03:00 the next day is under six hours after no full build, so only what is new is built
    monkeypatch.setattr(floor_nights, "REBUILD_EVERY", timedelta(days=2))
    tomorrow = await _keep(NOW + timedelta(days=1))

    assert list(tomorrow) == ["2026-12-16"] and calls["night_row"] == 2 + 1
    assert [event["place"] for event in _events(tomorrow["2026-12-16"].scans)] == ["B02A"]
    kept = floor_nights.kept_nights((CC, "701", "AAA"), next(iter(floor_nights._MEMORIES.values()))[0])
    assert list(kept) == [DAY_15, "2026-12-16"], "nothing is held of a night that is no longer kept"


async def test_a_night_built_before_its_data_was_whole_is_built_again_once_it_is():
    await _store(_pick(40))
    async with async_session() as db:
        await db.execute(AnalyticsTenantState.__table__.update().where(AnalyticsTenantState.customer_code == CC).values(
            analytics_watermark=NOW - timedelta(hours=45)))
        await db.commit()
    early = await _keep()
    assert early[DAY_15].is_whole is False and early[DAY_14].is_whole is True
    assert await _keep(NOW + timedelta(minutes=1)) == {}, "the data is no further"
    async with async_session() as db:
        await db.execute(AnalyticsTenantState.__table__.update().where(AnalyticsTenantState.customer_code == CC).values(
            analytics_watermark=NOW))
        await db.commit()
    assert list(await _keep(NOW + timedelta(minutes=2))) == [DAY_15]


async def test_the_oldest_of_ten_nights_knows_the_month_and_the_week_before_it(monkeypatch):
    monkeypatch.setattr(settings, "teams_floor_earlier_nights", 10)
    await _answer("GetSummarisedBalanceDetails", "LstSumQty", 24 * 17, [_balance(30)])
    await _store(_pick(24 * 40, place="B02A"), _pick(24 * 10 + 2))
    built = await _keep()

    assert len(built) == 9 and list(built)[-1] == "2026-12-07"
    oldest = built["2026-12-07"]
    assert [event["place"] for event in _events(oldest.scans)] == ["A01A"]
    assert [place[0] for place in oldest.scans["known"]["places"]] == ["B02A"], "a pick 30 days before that night"
    assert oldest.orders["stock"] == [["A01A", "10", [0, 30, 13 * 3600, 28]]], "a balance a week before it"


async def test_a_site_that_moves_to_another_warehouse_keeps_nothing_of_the_old_one(monkeypatch):
    from app.services import scoped_data
    from app.services.scoped_data import DataScope, Place

    await _store(_pick(40), _pick(40, place="Z01A", warehouse="BBB"))
    assert [event["place"] for event in _events((await _keep())[DAY_15].scans)] == ["A01A"]

    async def moved(db, code, *, company=None, **_more):
        return DataScope(code, site_ids=("AAA",), places=(Place("701", "BBB"),), company="701")

    monkeypatch.setattr(scoped_data, "sites_scope", moved)
    assert [event["place"] for event in _events((await _keep(NOW + timedelta(minutes=1)))[DAY_15].scans)] == ["Z01A"]


# ---- what the fast pass lists ----------------------------------------------------------------------

async def test_the_list_holds_tonight_and_last_night_at_once_and_an_earlier_night_once_it_is_kept():
    await _store(_pick(64), _pick(2), _due("90001"))
    before = (await _rows())["site_floor_deliveries"]
    assert [night["id"] for night in before["nights"]] == ["tonight", "last"], "nothing is kept of the others yet"
    assert before["deliveries"] == [["90001", "Corner Cafe", 0]]

    await _keep()
    index = (await _rows(NOW + timedelta(seconds=5)))["site_floor_deliveries"]
    assert [(night["id"], night["has_scans"]) for night in index["nights"]] == [
        ("tonight", True), ("last", False), (DAY_15, False), (DAY_14, True)]
    assert index["deliveries"] == [["90001", "Corner Cafe", 3], ["90001", "Corner Cafe", 0]]


async def test_the_five_rows_of_today_do_not_depend_on_the_nights_kept(monkeypatch):
    await _answer("GetSummarisedBalanceDetails", "LstSumQty", 30, [_balance(20)])
    await _answer("ListPickLinesByUser", "SelPickDetail", 3, [LIST_LINE])
    await _store(_pick(24 * 5, place="D04A"), _pick(40), _pick(20), _pick(2), _due("90001"))
    monkeypatch.setattr(settings, "teams_floor_earlier_nights", 1)
    two = await _rows()
    monkeypatch.setattr(floor_page, "_MEMORIES", {})
    monkeypatch.setattr(settings, "teams_floor_earlier_nights", 10)
    await _keep()
    eleven = await _rows()

    five = [name for name in two if name != "site_floor_deliveries"]
    assert len(five) == 5 and sorted(eleven) == sorted(two)
    assert {name: eleven[name] for name in five} == {name: two[name] for name in five}
    assert len(two["site_floor_deliveries"]["nights"]) == 2 and len(eleven["site_floor_deliveries"]["nights"]) == 11


# ---- writing -------------------------------------------------------------------------------------

def _kept(place: str = "A01A") -> dict[str, floor_nights.KeptNight]:
    return {DAY_15: floor_nights.KeptNight(NIGHT_15, True, NOW, {"start": NIGHT_15.start, "events": [[1, place]]},
                                           {"start": NIGHT_15.start, "lines": []})}


async def test_a_finished_nights_rows_go_under_their_night_and_are_written_again_once_a_day():
    mirror, tracker = InMemoryMirrorWriter(), ChangeTracker(max_age_seconds=floor_nights.REWRITE_SECONDS)
    write = lambda built, now: floor_nights.write_rows(mirror, tracker, CC, ALPHA, "701", built, now=now)  # noqa: E731
    night_key = (f"EYE#{CC}", f"CO#701#SITE#AAA#FLOORNIGHT#{DAY_15}")

    assert await write(_kept(), 1000.0) == 2
    assert sorted(sk for _pk, sk in mirror.items) == [
        f"CO#701#SITE#AAA#FLOORNIGHT#{DAY_15}", f"CO#701#SITE#AAA#FLOORORDERS#{DAY_15}"]
    assert mirror.items[night_key].ttl == 1000 + 2 * 86_400, "a finished night lives two days on the edge"
    assert mirror.items[night_key].as_of == NOW.isoformat(), "as of when it was built"
    assert await write(_kept(), 1000.0 + 6 * 3600) == 0, "built again after six hours and the same: not written"
    assert await write(_kept("C03A"), 1000.0 + 12 * 3600) == 1, "a late line changed its scans"
    assert await write(_kept("C03A"), 1000.0 + 24 * 3600) == 1, "the orders are a day old; the scans are not"


async def test_the_list_of_nights_waits_its_minute_like_tonights_orders():
    mirror, tracker = InMemoryMirrorWriter(), ChangeTracker(max_age_seconds=1800)
    write = lambda nights, now: floor_page.write_rows(  # noqa: E731
        mirror, tracker, CC, ALPHA, "701", {"site_floor_deliveries": {"as_of": "t", "deliveries": nights}}, now=now)

    assert await write([], 1000.0) == 1
    assert await write([["90001", "Corner Cafe", 0]], 1030.0) == 0, "it changed, and waits its minute"
    assert await write([["90001", "Corner Cafe", 0]], 1061.0) == 1


async def test_a_sweep_keeps_and_writes_the_earlier_nights_of_a_drawn_site_once(monkeypatch):
    await _store(_pick(40), _pick(2))
    mirror, tracker = InMemoryMirrorWriter(), ChangeTracker(max_age_seconds=floor_nights.REWRITE_SECONDS)

    async def at_night(db, code, site, **more):
        return await real(db, code, site, now=NOW, **more)

    real = floor_nights.keep
    monkeypatch.setattr(floor_nights, "keep", at_night)
    sweep = lambda: floor_nights.sweep_once(mirror, floors=FLOORS, only=[CC], tracker=tracker)  # noqa: E731

    assert await sweep() == [f"{CC}:AAA"]
    assert sorted(sk.removeprefix("CO#701#SITE#AAA#") for _pk, sk in mirror.items) == [
        f"FLOORNIGHT#{DAY_14}", f"FLOORNIGHT#{DAY_15}", f"FLOORORDERS#{DAY_14}", f"FLOORORDERS#{DAY_15}"]
    await sweep()
    assert mirror.put_count == 4, "nothing was built, so nothing is written"
    assert await floor_nights.sweep_once(mirror, floors={CC: {"BBB"}}, only=[CC]) == [], "a site with no drawn floor"
    monkeypatch.setattr(settings, "teams_floor_earlier_nights", 1)
    assert await sweep() == [], "one night kept: last night is the fast pass's, and this loop has nothing to do"


async def test_the_fast_pass_takes_an_earlier_nights_deliveries_as_they_were_listed_when_it_was_built(monkeypatch):
    await _store(_pick(64), _pick(2), _due("90001"))
    await _keep()
    worked_out, real = [], earlier_nights.listed_deliveries
    monkeypatch.setattr(earlier_nights, "listed_deliveries", lambda row: worked_out.append(row["start"]) or real(row))
    index = (await _rows())["site_floor_deliveries"]

    assert len(index["nights"]) == 4 and index["deliveries"] == [["90001", "Corner Cafe", 3], ["90001", "Corner Cafe", 0]]
    assert sorted(worked_out) == [START - DAY, START], "tonight and last night only: a night that is over keeps its listing"
