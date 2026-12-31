"""The rows of the Floor page the Teams edge mirrors (chunk 426), built from what was read.

Five rows, because they change at different speeds: what was known before each night, and for
tonight and last night the scans and the orders. Every time in a row is in seconds from the start
of its night. The wire shape is described in the shared contract (`mirror_rows.py`). The nights
before last night (chunk 430) are in `earlier_nights.py`.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone, tzinfo

from app.services.floor import place_facts
from app.services.floor.night import DAY, Night, day_of, night_of, nights_before
from app.services.floor.order_lines import ListLine, first_openings, lines_in, lists_in
from app.services.floor.reader import CaseSize
from app.services.floor.scans import FIELDS, SHARED, Scan, pack, short_names
from app.services.floor.stock_ledger import Balance, in_night, ledgers_of

#: Below DynamoDB's 400 KB item limit, with room for the key and the envelope.
MAX_ROW_BYTES = 350_000
#: Nothing feeds these yet; the page shows a placeholder while one is false.
CAPABILITIES = {"placeMaxQty": False, "palletContents": False, "expectedDeliveries": False, "putAwayRules": False}

#: Enough nights to find a week of usual ones among weekends and holidays.
NIGHTS_LOOKED_AT = 14
#: What says somebody worked on a delivery itself: its number comes with the scan. A load names a
#: box, and a box's label only suggests a number.
PICK_KINDS = ("pick", "empty")


@dataclass(frozen=True, slots=True)
class FloorReadings:
    """What was read for one site, in time order."""

    scans: list[Scan]
    answers: list


def nights_at(now: datetime, zone: tzinfo, earlier: int = 1) -> dict[str, Night]:
    """Tonight and the nights before it at a moment, newest first, by the page's own names: the two
    newest as ever, and one before them by the day it starts on (chunk 430).

    >>> list(nights_at(datetime(2026, 1, 2, tzinfo=timezone.utc), timezone.utc))
    ['tonight', 'last']
    >>> list(nights_at(datetime(2026, 1, 5, tzinfo=timezone.utc), timezone.utc, earlier=3))
    ['tonight', 'last', '2026-01-02', '2026-01-01']
    """
    tonight = night_of(now, zone)
    before = nights_before(tonight, zone, max(1, earlier))[::-1]
    return {"tonight": tonight, "last": before[0], **{day_of(night, zone): night for night in before[1:]}}


def deliveries_in(scans: Iterable[Scan], night: Night) -> set[str]:
    """The deliveries somebody worked on in the night.

    >>> deliveries_in([Scan(5, "pick", delivery="90001"), Scan(50, "pick", delivery="90002")], Night(0, 10))
    {'90001'}
    """
    return {scan.delivery for scan in scans if scan.delivery and night.has(scan.at)}


def delivery_entry(row, night: Night) -> dict:
    """One delivery as the page needs it: who for, where to, when, and how its risk moved until the
    night was over.

    (at risk since 01:00, usually ready 03:10) -> {"route": ..., "risk": [[46800, "at_risk", 54600]]}
    """
    def since_start(moment: str | datetime | None) -> int | None:
        if moment is None:
            return None
        at = datetime.fromisoformat(moment) if isinstance(moment, str) else moment
        return int(at.timestamp()) - night.start

    steps = [[since_start(step["at"]), step["tier"], since_start(step.get("usual_ready_at"))]
             for step in row.tier_history or []]
    return {"route": row.route, "customer": row.customer_name, "expected": row.lines_expected,
            "departure": since_start(row.departure_at),
            "risk": [step for step in steps if step[0] < night.end - night.start]}


def deliveries_of(found: Iterable, night: Night) -> dict[str, dict]:
    """Each delivery of the night by number. One that leaves on two days has two rows; the night's
    work was for the first departure after its start.

    (90001 leaves this morning and tomorrow morning) -> this morning's ; (no departure known) -> the last row
    """
    chosen: dict[str, object] = {}
    for row in sorted(found, key=lambda one: _departs(one, night), reverse=True):
        chosen[row.delivery_number] = row
    return {number: delivery_entry(chosen[number], night) for number in sorted(chosen)}


def _departs(row, night: Night) -> float:
    at = row.departure_at.timestamp() if row.departure_at else 0
    return at if at > night.start else float("inf")


def facts_row(readings: FloorReadings, *, now: datetime, zone: tzinfo) -> dict:
    """What was known before each night, and the usual nights before tonight.

    (30 days of scans) -> {"nights": {"tonight": {...}, "last": {...}}, "items": {}, "earlier": [...]}
    """
    nights = nights_at(now, zone)
    before = nights_before(nights["tonight"], zone, NIGHTS_LOOKED_AT)
    return {"capabilities": dict(CAPABILITIES),
            "nights": {name: {"start": night.start, "places": place_facts.places_before(
                within_month(readings.scans, night), night)} for name, night in nights.items()},
            "earlier": place_facts.earlier_nights(readings.scans, before), "incomplete": False}


def within_month(scans: list[Scan], night: Night) -> list[Scan]:
    """The scans of the 30 days before the night, so every night is judged on the same length."""
    return [scan for scan in scans if scan.at >= night.start - 30 * DAY]


def known_to(night: Night, data_as_of: datetime | None) -> datetime | None:
    """Up to which moment a night is known: as far as the data goes, and no further than its end,
    so the row of a night that is over stays the same. None while nothing says how far the data goes.

    >>> end = datetime(1970, 1, 2, 12, tzinfo=timezone.utc)
    >>> known_to(Night(43200, 129600), end.replace(hour=13)) == end, known_to(Night(43200, 129600), end.replace(hour=3)).hour
    (True, 3)
    >>> known_to(Night(43200, 129600), None) is None
    True
    """
    return min(data_as_of, datetime.fromtimestamp(night.end, timezone.utc)) if data_as_of else None


def night_row(readings: FloorReadings, night: Night, deliveries: Iterable, *, data_as_of: datetime | None) -> dict:
    """One night's scans, with its people and deliveries.

    (a night with 900 scans) -> {"start": ..., "words": [...], "events": [[5, 0, 1, 2, 2], ...], ...}
    """
    scans = [scan for scan in readings.scans if night.has(scan.at)]
    # Step 1: A night that is over is known up to its end and no further, so its row stays the same
    # and is not written again each minute
    read_to = known_to(night, data_as_of)
    about = {"data_as_of": read_to.isoformat() if read_to else None, "start": night.start,
             "fields": list(FIELDS), "shared": list(SHARED)}
    known = deliveries_of(deliveries, night)
    row = _packed(about, scans, known, night, incomplete=False)
    # Step 2: Drop the oldest scans and pack again, because their words, people and deliveries must
    # go with them, or cutting would never be enough
    while size_of(row) > MAX_ROW_BYTES and scans:
        scans = scans[max(1, len(scans) // 4):]
        row = _packed(about, scans, known, night, incomplete=True)
    return row


def unknown_delivery() -> dict:
    """A delivery somebody picked for that no delivery record knows: nothing but its scans is known.

    >>> unknown_delivery()
    {'route': None, 'customer': None, 'expected': None, 'departure': None, 'risk': []}
    """
    return {"route": None, "customer": None, "expected": None, "departure": None, "risk": []}


def _packed(about: dict, scans: list[Scan], known: dict[str, dict], night: Night, *, incomplete: bool) -> dict:
    words, events = pack(scans, night)
    touched = {scan.delivery for scan in scans}
    # one at risk stays although nobody scanned it yet: that is the one to look at
    listed = {number: one for number, one in known.items() if number in touched or one["risk"]}
    # Chunk 430: one somebody picked for stays although no delivery record knows it, which is so
    # until a package is made for it; otherwise the page would say its number was never picked
    picked = {scan.delivery for scan in scans if scan.delivery and scan.kind in PICK_KINDS}
    listed |= {number: unknown_delivery() for number in picked - known.keys()}
    return {**about, "people": short_names(scan.who for scan in scans if scan.who),
            "deliveries": dict(sorted(listed.items())), "words": words, "events": events, "incomplete": incomplete}


def size_of(row: dict) -> int:
    """The bytes a row takes in the mirror.

    >>> size_of({"a": 1})
    8
    """
    return len(json.dumps(row).encode())


def fit_facts(facts: dict) -> dict:
    """The facts as they are when they fit; else without the places picked least, again and again,
    and marked incomplete. Only the names of items that are left stay.

    (71 KB) -> unchanged ; (a site of 9,000 places) -> its busiest ones
    """
    while size_of(facts) > MAX_ROW_BYTES and any(night["places"] for night in facts["nights"].values()):
        nights = {name: {**night, "places": sorted(night["places"], key=lambda place: -place[1])[
            :len(night["places"]) * 3 // 4]} for name, night in facts["nights"].items()}
        facts = {**facts, "nights": nights, "incomplete": True}
        named = _items_of_places(facts)
        # Only the names of what is left stay; an item of the night without one shows its number
        facts["items"] = {item: name for item, name in facts["items"].items() if item in named}
    return facts


def _items_of_places(facts: Mapping) -> set[str]:
    return {item for night in facts["nights"].values() for place in night["places"] for item, _ in place[5]}


def orders_row(readings: FloorReadings, night: Night) -> dict:
    """One night's order lines, pick lists and the stock of each place over time.

    (a night) -> {"stock": [[place, item, steps]], "lines": [...], "lists": [...]}
    """
    # Step 1: Leave out what came after the night, because it was not known then
    answers = [one for one in readings.answers if one.at < night.end]
    scans = [scan for scan in readings.scans if scan.at < night.end]
    openings = first_openings(one for one in answers if isinstance(one, ListLine))
    ledgers = ledgers_of([one for one in answers if isinstance(one, Balance)], scans, _factors(openings, readings.answers))
    stock = [[place, item, in_night(found, night)] for (place, item), found in ledgers.items()]
    # Step 2: The places where nothing moved stand first, so they give way first if the row is too large
    stock = sorted((one for one in stock if one[2]), key=lambda one: len(one[2]))
    row = {"start": night.start, "stock": stock, "lines": lines_in(openings, scans, night),
           "lists": lists_in(openings, night), "incomplete": False}
    return cut_to_fit(row, ("lines", "lists", "stock"))


def _factors(openings: Iterable[ListLine], answers: Iterable) -> dict[tuple[str, str], float]:
    """How many stock units each unit of an item holds. The unit an item is picked in is the unit its
    stock is held in, so that one needs no case size.

    >>> _factors([], [CaseSize(5, "10", "CS", 12)])
    {('10', 'CS'): 12}
    """
    # A case size is a fact about the item and not an event, so one read later also tells what an
    # earlier receipt held
    picked_in = {(line.item, line.unit): 1.0 for line in openings if line.unit}
    return picked_in | {(one.item, one.unit): one.factor for one in answers if isinstance(one, CaseSize)}


def case_sizes(answers: Iterable) -> frozenset[tuple[str, str, float]]:
    """Every case size among the answers. An orders row is built with all of them, also those read
    after its night, so a row kept from an earlier pass is good only while they are the same.

    >>> sorted(case_sizes([CaseSize(5, "10", "CS", 12), CaseSize(9, "10", "CS", 12), Balance(1, "A01A", "10", 4)]))
    [('10', 'CS', 12)]
    """
    return frozenset((one.item, one.unit, one.factor) for one in answers if isinstance(one, CaseSize))


def cut_to_fit(row: dict, lists: tuple[str, ...], *, max_bytes: int = MAX_ROW_BYTES) -> dict:
    """The row as it is when it fits; else without the first quarter of its lists, again and again,
    and marked incomplete. The least useful stand first, so the newest stay.

    >>> cut_to_fit({"events": [1, 2, 3, 4], "incomplete": False}, ("events",), max_bytes=40)
    {'events': [3, 4], 'incomplete': True}
    """
    while size_of(row) > max_bytes and any(row[name] for name in lists):
        row = {**row, "incomplete": True, **{name: row[name][max(1, len(row[name]) // 4):] for name in lists}}
    return row


def items_in(facts: Mapping, nights: Iterable[Mapping], orders: Iterable[Mapping]) -> set[str]:
    """Every item number the rows mention, to look up their names once.

    >>> items_in({"nights": {"last": {"places": [["A01A", 1, None, None, [], [["10", 1]]]]}}},
    ...          [{"fields": ["at", "item"], "events": [[5, 0]], "words": ["11"]}],
    ...          [{"stock": [["A01A", "12", []]], "lines": [["90001", "13"]]}]) == {"10", "11", "12", "13"}
    True
    """
    found = _items_of_places(facts)
    for row in nights:
        found |= _column(row, "item")
    for row in orders:
        found |= {one[1] for one in (*row["stock"], *row["lines"])}
    return found


def _column(row: Mapping, field: str) -> set[str]:
    """The words one shared column of a packed night uses."""
    at = row["fields"].index(field)
    return {row["words"][event[at]] for event in row["events"] if len(event) > at and event[at] is not None}


def tidy(name: str | None, item: str) -> str:
    """An item name fit to read, or its number when the name is unknown.

    >>> tidy("ALE PALE _2ltr", "10"), tidy(None, "10")
    ('Ale pale, 2ltr', 'Item 10')
    """
    return name.strip().capitalize().replace(" _", ", ") if name and name.strip() else f"Item {item}"
