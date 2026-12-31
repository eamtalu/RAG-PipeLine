"""The nights before last night (chunk 430), so a delivery picked days ago can still be opened.

Each of them is a pair of rows that stands on its own: the night's scans with what was known
before it, and its orders, each with the names of the items it mentions. Beside them goes one list
of every kept night and the deliveries the page lists in it, for the night list and the search.
Pure rules; `app/services/teams/floor_page.py` reads, keeps and writes.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, tzinfo

from app.services.floor import place_facts, rows
from app.services.floor.night import DAY, Night, nights_before

#: The tiers the page counts as late (`state/floor/night.ts` on the edge).
LATE_TIERS = ("at_risk", "left_behind")
#: What the page counts as work on a delivery, besides a box that was loaded.
TRIED = ("pick", "empty")


def night_row(readings: rows.FloorReadings, night: Night, deliveries: Iterable, *, zone: tzinfo,
              data_as_of: datetime | None) -> dict:
    """One night that is over: its scans, people and deliveries as last night has them, and with
    them what the facts row holds for the two newest nights, so this row needs no other.

    (a night of 900 scans) -> {"start": ..., "events": [...], "known": {"places": [...], "earlier": [...]}}
    """
    before = nights_before(night, zone, rows.NIGHTS_LOOKED_AT)
    known = {"places": place_facts.places_before(rows.within_month(readings.scans, night), night),
             "earlier": place_facts.earlier_nights(readings.scans, before), "incomplete": False}
    return {**rows.night_row(readings, night, deliveries, data_as_of=data_as_of), "known": known}


def items_of_night(row: Mapping) -> set[str]:
    """Every item number a night's row mentions, in its scans and in what was known before it.

    >>> sorted(items_of_night({"fields": ["at", "item"], "events": [[5, 0]], "words": ["11"],
    ...                        "known": {"places": [["A01A", 1, None, None, [], [["10", 1]]]]}}))
    ['10', '11']
    """
    return rows.items_in({"nights": {"night": row["known"]}}, [row], [])


def items_of_orders(row: Mapping) -> set[str]:
    """Every item number a night's orders mention.

    >>> sorted(items_of_orders({"stock": [["A01A", "12", []]], "lines": [["90001", "13"]]}))
    ['12', '13']
    """
    return rows.items_in({"nights": {}}, [], [row])


def _named(items: Iterable[str], names: Mapping[str, str]) -> dict[str, str]:
    return {item: rows.tidy(names.get(item), item) for item in sorted(items)}


def finished_night(row: dict, names: Mapping[str, str], *, max_bytes: int = rows.MAX_ROW_BYTES) -> dict:
    """The night with the names of its items, as it is when it fits one row. Else what is least
    needed to follow a delivery gives way first: the places picked least before the night, again
    and again, then the usual nights, then the names. The scans are never cut here.

    (160 KB) -> the row with its names ; (a site of 9,000 places) -> its busiest ones, known.incomplete
    """
    known = row["known"]
    fitted = {**row, "items": _named(items_of_night(row), names)}
    # Step 1: Give up the quietest places and the names only they brought, because a place nobody
    # picked from says least about the night
    while rows.size_of(fitted) > max_bytes and known["places"]:
        busiest = sorted(known["places"], key=lambda place: -place[1])[:len(known["places"]) * 3 // 4]
        known = {**known, "places": busiest, "incomplete": True}
        fitted = {**fitted, "known": known}
        fitted["items"] = _named(items_of_night(fitted), names)
    # Step 2: Then the usual nights, then the names, otherwise the store would refuse the whole
    # row and the night could not be opened at all
    if rows.size_of(fitted) > max_bytes:
        fitted = {**fitted, "known": {**known, "earlier": [], "incomplete": True}}
    return {**fitted, "items": {}} if rows.size_of(fitted) > max_bytes else fitted


def finished_orders(row: dict, names: Mapping[str, str], *, max_bytes: int = rows.MAX_ROW_BYTES) -> dict:
    """A night's orders with the names of their items, or without the names where they do not fit.

    >>> finished_orders({"stock": [["A01A", "12", []]], "lines": []}, {"12": "RUM"})["items"]
    {'12': 'Rum'}
    >>> finished_orders({"stock": [["A01A", "12", []]], "lines": []}, {"12": "RUM"}, max_bytes=10)["items"]
    {}
    """
    named = {**row, "items": _named(items_of_orders(row), names)}
    return named if rows.size_of(named) <= max_bytes else {**row, "items": {}}


def _read_to(row: Mapping) -> int:
    """How far into its night the page looks: to where the data ends, and a day at most.

    >>> _read_to({"start": 100, "data_as_of": "1970-01-01T00:02:00+00:00"}), _read_to({"start": 100, "data_as_of": None})
    (20, 0)
    """
    if not row.get("data_as_of"):
        return 0
    return max(0, min(DAY, int(datetime.fromisoformat(row["data_as_of"]).timestamp() - row["start"])))


def _worked(row: Mapping, read_to: int) -> set[str]:
    """The deliveries somebody picked for, tried to pick for, or loaded a box of, up to a moment."""
    kind_at, delivery_at, box_at = (row["fields"].index(field) for field in ("kind", "delivery", "box"))
    found: set[str] = set()
    for event in row["events"]:
        if event[0] > read_to or len(event) <= delivery_at or event[delivery_at] is None:
            continue
        kind = row["words"][event[kind_at]]
        has_box = len(event) > box_at and bool(event[box_at])
        if kind in TRIED or (kind == "load" and has_box):
            found.add(row["words"][event[delivery_at]])
    return found


def _is_late(delivery: Mapping, read_to: int) -> bool:
    """Whether a delivery's latest risk step up to a moment is a late one.

    >>> _is_late({"risk": [[50, "at_risk", None]]}, 60), _is_late({"risk": [[50, "at_risk", None]]}, 40)
    (True, False)
    >>> _is_late({"risk": [[50, "at_risk", None], [90, "none", None]]}, 100), _is_late({"risk": []}, 100)
    (False, False)
    """
    reached = [tier for at, tier, _ready in delivery["risk"] if at <= read_to]
    return bool(reached) and reached[-1] in LATE_TIERS


def listed_deliveries(row: Mapping) -> list[str]:
    """The deliveries the page lists at the end of a night, by the page's own rule (`deliveriesAt`
    in `state/floor/night.ts` on the edge): one a delivery record knows, with a pick, a try or a
    loaded box in the night, or late. A number listed here opens on the page, and no other does.

    (90001 picked, 90002 only watched, 90003 at risk and never started) -> ["90001", "90003"]
    """
    read_to = _read_to(row)
    worked = _worked(row, read_to)
    return sorted(number for number, delivery in row["deliveries"].items()
                  if number in worked or _is_late(delivery, read_to))


@dataclass(frozen=True, slots=True)
class Listing:
    """What the list of nights says of one night: whether anybody scanned in it, and the deliveries
    the page lists in it, each with its customer. A night that is over keeps its listing, so the
    fast pass works out tonight's and last night's only."""

    has_scans: bool
    deliveries: tuple[tuple[str, str | None], ...]


def listing_of(row: Mapping) -> Listing:
    """One night's listing, from its row of scans.

    (90001 picked for Quay Bistro, nothing else) -> Listing(True, (("90001", "Quay Bistro"),))
    """
    listed = tuple((number, row["deliveries"][number]["customer"]) for number in listed_deliveries(row))
    return Listing(bool(row["events"]), listed)


def deliveries_index(nights: Mapping[str, Night], listings: Mapping[str, Listing]) -> dict:
    """Every kept night, newest first, and every delivery listed in one of them with its customer
    and its night. The oldest night stands first among the deliveries, so it gives way first where
    they do not fit one row.

    (tonight with 90003, last night with 90001) -> {"nights": [{"id": "tonight", ...}, {"id": "last", ...}],
    "deliveries": [["90001", "Quay Bistro", 1], ["90003", "Corner Cafe", 0]], "incomplete": False}
    """
    at = {name: place for place, name in enumerate(nights)}
    listed = [[number, customer, at[name]] for name in reversed(list(nights)) for number, customer in listings[name].deliveries]
    about = [{"id": name, "start": night.start, "has_scans": listings[name].has_scans} for name, night in nights.items()]
    return rows.cut_to_fit({"nights": about, "deliveries": listed, "incomplete": False}, ("deliveries",))
