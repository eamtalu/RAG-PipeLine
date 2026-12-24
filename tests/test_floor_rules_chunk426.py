"""Chunk 426: the pure rules behind the Floor page that a doctest does not show well."""
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from app.services.floor import rows
from app.services.floor.night import Night, night_before, night_of
from app.services.floor.order_lines import ListLine
from app.services.floor.reader import CaseSize
from app.services.floor.scans import FIELDS, SHARED, Scan
from app.services.floor.stock_ledger import Balance
from app.services.floor.window import RollingWindow

UTC = timezone.utc
NOW = datetime(2026, 1, 10, 12, tzinfo=UTC)
NIGHT = Night(1_000_000, 1_086_400)


# ------------------------------------------------------------------ the night

@pytest.mark.parametrize("day, hours", [((2026, 3, 28), 23), ((2026, 10, 24), 25), ((2026, 6, 1), 24)])
def test_a_night_runs_from_noon_to_noon_on_the_sites_clock_also_when_the_clock_changes(day, hours):
    london = ZoneInfo("Europe/London")
    night = night_of(datetime(*day, 23, tzinfo=london), london)

    assert [datetime.fromtimestamp(at, london).hour for at in (night.start, night.end)] == [12, 12]
    assert (night.end - night.start) / 3600 == hours
    assert night_before(night_of(datetime.fromtimestamp(night.end, london), london), london) == night


# ------------------------------------------------------------------ what is kept between passes

class _Log:
    """A log whose lines can arrive late; it remembers which periods were read."""

    def __init__(self):
        self.lines, self.reads = [], []

    def write(self, when: datetime, item: str = "10"):
        self.lines.append(Scan(int(when.timestamp()), "pick", item=item))

    async def read(self, since, until):
        self.reads.append((since, until))
        return [line for line in self.lines if since.timestamp() <= line.at < until.timestamp()]


async def test_the_first_pass_reads_everything_in_steps_and_the_next_only_the_newest_part():
    log, window = _Log(), RollingWindow(keep=timedelta(days=2), step=timedelta(hours=12))
    log.write(NOW - timedelta(hours=40))
    log.write(NOW - timedelta(days=3))

    assert len(await window.up_to(NOW, log.read)) == 1, "older than what is kept"
    assert len(log.reads) == 4
    log.reads.clear()
    log.write(NOW + timedelta(seconds=20))
    assert len(await window.up_to(NOW + timedelta(minutes=1), log.read)) == 2
    assert log.reads == [(NOW - timedelta(minutes=30), NOW + timedelta(minutes=1))]


async def test_a_line_that_arrives_late_is_found_and_none_is_held_twice():
    log, window = _Log(), RollingWindow(keep=timedelta(days=2), step=timedelta(days=1))
    log.write(NOW - timedelta(minutes=10), "early")
    await window.up_to(NOW, log.read)
    log.write(NOW - timedelta(minutes=20), "late")
    assert [s.item for s in await window.up_to(NOW + timedelta(minutes=1), log.read)] == ["late", "early"]
    # held up for ten hours by an outage: found by the hourly deep read
    log.write(NOW - timedelta(hours=10), "outage")
    assert len(await window.up_to(NOW + timedelta(minutes=2), log.read)) == 2
    assert len(await window.up_to(NOW + timedelta(minutes=61), log.read)) == 3


async def test_a_failed_read_leaves_what_was_held():
    log, window = _Log(), RollingWindow(keep=timedelta(days=2), step=timedelta(days=1))
    log.write(NOW - timedelta(minutes=10))
    await window.up_to(NOW, log.read)

    async def broken(since, until):
        raise RuntimeError("database away")

    with pytest.raises(RuntimeError):
        await window.up_to(NOW + timedelta(minutes=1), broken)
    assert len(await window.up_to(NOW + timedelta(minutes=2), log.read)) == 1


async def test_what_is_older_than_kept_falls_away():
    log, window = _Log(), RollingWindow(keep=timedelta(days=2), step=timedelta(days=1))
    log.write(NOW - timedelta(hours=47))
    await window.up_to(NOW, log.read)
    assert await window.up_to(NOW + timedelta(hours=2), log.read) == []


# ------------------------------------------------------------------ the rows

def _line(at, delivery="90001", item="10", wanted=4, unit="EA", no="1", place="A01A", state="40"):
    return ListLine(NIGHT.start + at, delivery, no, ("o1", "1", "0"), item, wanted, state, place, unit)


def test_a_receipt_in_cases_counts_in_single_units_and_an_unknown_case_leaves_the_stock_unknown():
    receipts = [Scan(NIGHT.start + 50, "receipt", "IN", item, 2, unit=unit)
                for item, unit in (("10", "CS"), ("11", "CS"), ("12", "KG"))]
    read = rows.FloorReadings(receipts, [CaseSize(0, "10", "CS", 12), _line(5, item="12", unit="KG")])
    stock = {item: steps for _place, item, steps in rows.orders_row(read, NIGHT)["stock"]}
    assert stock == {"10": [50, 24], "11": [50, None], "12": [50, 2]}


def test_a_list_opened_many_times_is_one_wish():
    read = rows.FloorReadings([Scan(NIGHT.start + 60, "pick", "A01A", "10", 1, delivery="90001")],
                              [_line(at) for at in (50, 70, 90)] + [_line(95, state="50", place="PACK")])
    assert rows.orders_row(read, NIGHT)["lines"] == [["90001", "10", "A01A", [50, 4], "EA", 50, [60, 1]]]


def test_a_night_only_knows_its_own_scans_and_what_was_read_before_its_end():
    scans = [Scan(NIGHT.start - 5, "pick", "A01A", "10", 1), Scan(NIGHT.start + 5, "pick", "A01A", "10", 1),
             Scan(NIGHT.end, "pick", "A01A", "10", 1)]
    read = rows.FloorReadings(scans, [Balance(NIGHT.start - 60, "10", "A01A", 9), Balance(NIGHT.end + 5, "10", "A01A", 50)])
    night = rows.night_row(read, NIGHT, [], data_as_of=datetime.fromtimestamp(NIGHT.end + 900, UTC))

    assert [event[0] for event in night["events"]] == [5]
    assert night["data_as_of"] == datetime.fromtimestamp(NIGHT.end, UTC).isoformat(), "it is over, so it stays the same"
    assert rows.orders_row(read, NIGHT)["stock"] == [["A01A", "10", [0, 8, 5, 7]]]


def test_a_row_too_large_keeps_the_newest_and_says_so():
    scans = [Scan(NIGHT.start + n, "fail", "A01A", reason=f"answer {n} " + "x" * 200) for n in range(3000)]
    row = rows.night_row(rows.FloorReadings(scans, []), NIGHT, [], data_as_of=None)
    # the words of the scans that are left out must go as well, or cutting would never be enough
    assert row["incomplete"] is True and row["events"][-1][0] == 2999 and len(row["events"]) > 500
    assert max(value for event in row["events"] for field, value in zip(FIELDS, event)
               if field in SHARED and value is not None) < len(row["words"])


def test_the_usual_nights_leave_out_a_quiet_one_and_each_noon_stays_a_noon():
    now = datetime(2026, 1, 12, 3, tzinfo=UTC)
    tonight = night_of(now, UTC)
    scans = [Scan(tonight.start - 86_400 * day + n, "pick", "A01A", "10", 1)
             for day, picks in ((1, 40), (2, 3), (3, 44)) for n in range(picks)]
    facts = rows.facts_row(rows.FloorReadings(sorted(scans, key=lambda s: s.at), []), now=now, zone=UTC)
    assert [(tonight.start - night["start"]) // 86_400 for night in facts["earlier"]] == [3, 1]
    assert [sum(night["picks"]) for night in facts["earlier"]] == [44, 40]
    assert facts["nights"]["tonight"]["places"][0][1] == 87 and facts["nights"]["last"]["places"][0][1] == 47


# ------------------------------------------------------------------ found by the review

async def test_a_scan_in_the_second_of_the_cut_is_held_once():
    window = RollingWindow(keep=timedelta(days=2), step=timedelta(days=1))
    start = NOW + timedelta(milliseconds=500)

    async def database(since, until):
        # the database compares to the millisecond, a held scan knows only its second
        at = start - timedelta(minutes=30) + timedelta(milliseconds=100)
        return [Scan(int(at.timestamp()), "pick")] if since <= at < until else []

    await window.up_to(start, database)
    assert len(await window.up_to(start + timedelta(seconds=1), database)) == 1


async def test_lines_loaded_days_late_are_found_by_the_full_read():
    log, window = _Log(), RollingWindow(keep=timedelta(days=9), step=timedelta(days=1))
    await window.up_to(NOW, log.read)
    log.write(NOW - timedelta(days=5))
    assert await window.up_to(NOW + timedelta(hours=2), log.read) == []
    assert len(await window.up_to(NOW + timedelta(hours=6), log.read)) == 1


def _stock_of(scans, answers=()):
    return rows.orders_row(rows.FloorReadings(scans, list(answers)), NIGHT)["stock"]


def test_a_count_of_one_batch_corrects_a_stock_known_from_a_receipt():
    receipt = Scan(NIGHT.start + 50, "receipt", "IN", "10", 20, unit="EA")
    count = Scan(NIGHT.start + 60, "count", "IN", "10", 4, system=6)
    assert _stock_of([receipt, count], [_line(5)]) == [["IN", "10", [50, 20, 60, 18]]]


def test_a_second_list_for_one_line_leaves_the_other_line_of_the_item_wanted():
    first = [ListLine(NIGHT.start + 10, "90001", "1", ("o1", no, "0"), "10", wanted, "40", "A01A", "EA")
             for no, wanted in (("1", 7), ("2", 10))]
    again = ListLine(NIGHT.start + 90, "90001", "2", ("o1", "1", "0"), "10", 2, "40", "A01A", "EA")
    read = rows.FloorReadings([Scan(NIGHT.start + 20, "pick", "A01A", "10", 5, delivery="90001")], [*first, again])
    assert rows.orders_row(read, NIGHT)["lines"][0][3] == [10, 17, 90, 17]


def test_a_list_opened_before_noon_belongs_to_the_night_that_picks_it():
    early = [_line(-60), _line(-60, delivery="90002"), _line(-50, delivery="90003"), _line(-90_000, delivery="90004")]
    scans = [Scan(NIGHT.start - 5, "pick", "A01A", "10", 4, delivery="90002"),
             Scan(NIGHT.start + 60, "pick", "A01A", "10", 3, delivery="90001")]
    lines = {line[0]: line for line in rows.orders_row(rows.FloorReadings(scans, early), NIGHT)["lines"]}
    # 90002 was done before noon, 90004 was opened the day before
    assert sorted(lines) == ["90001", "90003"]
    assert lines["90001"][3:] == [[0, 4], "EA", 0, [60, 3]]


class _Delivery:
    def __init__(self, no, departs, tiers=()):
        self.delivery_number, self.route, self.customer_name, self.lines_expected = no, "L1", "Corner Cafe", 3
        self.departure_at = datetime.fromtimestamp(departs, UTC) if departs else None
        self.tier_history = [{"at": datetime.fromtimestamp(at, UTC).isoformat(), "tier": tier} for at, tier in tiers]


def test_a_night_takes_the_departure_that_follows_it_and_no_later_risk():
    this = _Delivery("90001", NIGHT.start + 60_000, [(NIGHT.start + 50, "watch"), (NIGHT.end + 5, "at_risk")])
    after = _Delivery("90001", NIGHT.end + 60_000, [(NIGHT.end + 9, "at_risk")])
    scans = [Scan(NIGHT.start + 5, "pick", "A01A", "10", 1, delivery="90001")]
    row = rows.night_row(rows.FloorReadings(scans, []), NIGHT, [this, after], data_as_of=None)
    assert row["deliveries"]["90001"]["departure"] == 60_000
    assert row["deliveries"]["90001"]["risk"] == [[50, "watch", None]]


def test_a_noon_departure_belongs_to_the_night_that_picked_it():
    noon, next_noon = _Delivery("1", NIGHT.start, []), _Delivery("1", NIGHT.end, [])
    assert rows.deliveries_of([noon, next_noon], NIGHT)["1"]["departure"] == NIGHT.end - NIGHT.start


def test_a_night_cut_short_drops_the_people_and_deliveries_of_what_is_left_out():
    scans = [Scan(NIGHT.start + n, "pick", "A01A", who=f"P{n} " + "x" * 200, delivery=str(n)) for n in range(1500)]
    risky = _Delivery("late", NIGHT.start + 60_000, [(NIGHT.start + 50, "at_risk")])
    deliveries = [*(_Delivery(str(n), NIGHT.start + 60_000) for n in range(1500)), risky]
    row = rows.night_row(rows.FloorReadings(scans, []), NIGHT, deliveries, data_as_of=None)
    assert rows.size_of(row) <= rows.MAX_ROW_BYTES and row["incomplete"] is True and row["events"]
    assert set(row["deliveries"]) == {str(1500 - n) for n in range(1, len(row["events"]) + 1)} | {"late"}


def test_the_facts_of_a_huge_site_keep_their_busiest_places_and_fit():
    places = [[f"P{n}", n, None, None, [], [[str(n), n]]] for n in range(9000)]
    facts = {"nights": {name: {"start": 0, "places": list(places)} for name in ("tonight", "last")},
             "items": {str(n): "A long name of an item" for n in range(9000)}, "incomplete": False}
    cut = rows.fit_facts(facts)
    assert rows.size_of(cut) <= rows.MAX_ROW_BYTES and cut["incomplete"] is True
    assert all(night["places"][0][0] == "P8999" for night in cut["nights"].values())
    assert set(cut["items"]) == {item for place in cut["nights"]["last"]["places"] for item, _ in place[5]}
