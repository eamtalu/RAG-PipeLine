"""The rows of the Floor page the Teams edge mirrors (chunk 426), built from what was read.

Five rows, because they change at different speeds: what was known before each night, and for
tonight and last night the scans and the orders. Every time in a row is in seconds from the start
of its night. The wire shape is described in the shared contract (`mirror_rows.py`).
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone, tzinfo

from app.services.floor import place_facts
from app.services.floor.night import DAY, Night, night_before, night_of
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


@dataclass(frozen=True, slots=True)
class FloorReadings:
    """What was read for one site, in time order."""

    scans: list[Scan]
    answers: list


def nights_at(now: datetime, zone: tzinfo) -> dict[str, Night]:
    """Tonight and last night at a moment, by the page's own names.

    >>> list(nights_at(datetime(2026, 1, 2, tzinfo=timezone.utc), timezone.utc))
    ['tonight', 'last']
    """
    tonight = night_of(now, zone)
    return {"tonight": tonight, "last": night_before(tonight, zone)}


def deliveries_in(scans: Iterable[Scan], night: Night) -> set[str]:
    """The deliveries somebody worked on in the night.

    >>> deliveries_in([Scan(5, "pick", delivery="90001"), Scan(50, "pick", delivery="90002")], Night(0, 10))
    {'90001'}
    """
    return {scan.delivery for scan in scans if scan.delivery and night.has(scan.at)}


def delivery_entry(row, night: Night) -> dict:
    """One delivery as the page needs it: who for, where to, when, and how its risk moved.

    (at risk since 01:00, usually ready 03:10) -> {"route": ..., "risk": [[46800, "at_risk", 54600]]}
    """
    def since_start(moment: str | datetime | None) -> int | None:
        if moment is None:
            return None
        at = datetime.fromisoformat(moment) if isinstance(moment, str) else moment
        return int(at.timestamp()) - night.start

    return {"route": row.route, "customer": row.customer_name, "expected": row.lines_expected,
            "departure": since_start(row.departure_at),
            "risk": [[since_start(step["at"]), step["tier"], since_start(step.get("usual_ready_at"))]
                     for step in row.tier_history or []]}


def facts_row(readings: FloorReadings, *, now: datetime, zone: tzinfo) -> dict:
    """What was known before each night, and the usual nights before tonight.

    (30 days of scans) -> {"nights": {"tonight": {...}, "last": {...}}, "items": {}, "earlier": [...]}
    """
    nights = nights_at(now, zone)
    # Step 1: Go back night by night, not by 24 hours, so the clock change keeps every noon in place
    before = [nights["last"]]
    while len(before) < NIGHTS_LOOKED_AT:
        before.insert(0, night_before(before[0], zone))
    return {"capabilities": dict(CAPABILITIES),
            "nights": {name: {"start": night.start, "places": place_facts.places_before(
                _within_month(readings.scans, night), night)} for name, night in nights.items()},
            "earlier": place_facts.earlier_nights(readings.scans, before)}


def _within_month(scans: list[Scan], night: Night) -> list[Scan]:
    """The scans of the 30 days before the night, so both nights are judged on the same length."""
    return [scan for scan in scans if scan.at >= night.start - 30 * DAY]


def night_row(readings: FloorReadings, night: Night, deliveries: Iterable, *, data_as_of: datetime | None) -> dict:
    """One night's scans, with its people and deliveries.

    (a night with 900 scans) -> {"start": ..., "words": [...], "events": [[5, 0, 1, 2, 2], ...], ...}
    """
    scans = [scan for scan in readings.scans if night.has(scan.at)]
    # Step 1: A night that is over is known up to its end and no further, so its row stays the same
    # and is not written again each minute
    known_to = min(data_as_of, datetime.fromtimestamp(night.end, timezone.utc)) if data_as_of else None
    about = {"data_as_of": known_to.isoformat() if known_to else None, "start": night.start, "fields": list(FIELDS),
             "shared": list(SHARED), "people": short_names(scan.who for scan in scans if scan.who),
             "deliveries": {one.delivery_number: delivery_entry(one, night) for one in deliveries}}
    row = _packed(about, scans, night, incomplete=False)
    # Step 2: Drop the oldest scans and pack again, because their words must go with them
    while _size(row) > MAX_ROW_BYTES and scans:
        scans = scans[max(1, len(scans) // 4):]
        row = _packed(about, scans, night, incomplete=True)
    return row


def _packed(about: dict, scans: list[Scan], night: Night, *, incomplete: bool) -> dict:
    words, events = pack(scans, night)
    return {**about, "words": words, "events": events, "incomplete": incomplete}


def _size(row: dict) -> int:
    return len(json.dumps(row).encode())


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
    picked_in = {(line.item, line.unit): 1.0 for line in openings if line.unit}
    return picked_in | {(one.item, one.unit): one.factor for one in answers if isinstance(one, CaseSize)}


def cut_to_fit(row: dict, lists: tuple[str, ...], *, max_bytes: int = MAX_ROW_BYTES) -> dict:
    """The row as it is when it fits; else without the first quarter of its lists, again and again,
    and marked incomplete. The least useful stand first, so the newest stay.

    >>> cut_to_fit({"events": [1, 2, 3, 4], "incomplete": False}, ("events",), max_bytes=40)
    {'events': [3, 4], 'incomplete': True}
    """
    while _size(row) > max_bytes and any(row[name] for name in lists):
        row = {**row, "incomplete": True, **{name: row[name][max(1, len(row[name]) // 4):] for name in lists}}
    return row


def items_in(facts: Mapping, nights: Iterable[Mapping], orders: Iterable[Mapping]) -> set[str]:
    """Every item number the rows mention, to look up their names once.

    >>> items_in({"nights": {"last": {"places": [["A01A", 1, None, None, [], [["10", 1]]]]}}},
    ...          [{"fields": ["at", "item"], "events": [[5, 0]], "words": ["11"]}],
    ...          [{"stock": [["A01A", "12", []]], "lines": [["90001", "13"]]}]) == {"10", "11", "12", "13"}
    True
    """
    found = {item for one in facts["nights"].values() for place in one["places"] for item, _ in place[5]}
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
