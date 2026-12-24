"""What each delivery wants and the pick lists it was picked from (chunk 426).

Both come from what the WMS answered when somebody opened a pick list on a handheld, so an order
nobody opened yet is not known here.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass

from app.services.floor.night import Night
from app.services.floor.scans import Scan

#: The WMS shows a picked line again from its packing place; that is no new wish.
PICKED = "50"
#: A list opened this long before noon is still picked in the night after it.
OPENED_EARLY = 6 * 3600


@dataclass(frozen=True, slots=True)
class ListLine:
    """One line of a pick list as a handheld showed it."""

    at: int
    delivery: str
    #: The number of the pick list within its delivery.
    list_no: str
    #: Order number, line and suffix.
    order_line: tuple[str, str, str]
    item: str
    wanted: float
    state: str
    place: str
    unit: str | None


def first_openings(lines: Iterable[ListLine]) -> list[ListLine]:
    """Each line of each list once, when it was first shown. A list is opened again and again while
    it is picked; counting each time would make the order look several times as big.

    >>> line = lambda at, no: ListLine(at, "90001", no, ("o", "1", "0"), "10", 4, "40", "A01A", "EA")
    >>> [(l.at, l.list_no) for l in first_openings([line(90, "1"), line(50, "1"), line(95, "2")])]
    [(50, '1'), (95, '2')]
    """
    seen: dict[tuple, ListLine] = {}
    for line in sorted(lines, key=lambda one: one.at):
        if line.state != PICKED and line.wanted:
            seen.setdefault((line.delivery, line.list_no, line.order_line, line.item, line.wanted, line.place), line)
    return list(seen.values())


def wanted_over_time(openings: list[tuple[int, object, float]], tries: list[tuple[int, float]]) -> list[tuple[int, float]]:
    """How much a delivery wants of one item in total, each time a pick list for it was opened.
    What was not picked comes back on a second list under the same order line: it replaces the
    first wish, because adding both would make the order look twice as big.

    >>> wanted_over_time([(10, "line 46", 48), (90, "line 46", 48)], [(20, 0)])
    [(10, 48), (90, 48)]
    >>> wanted_over_time([(10, "line 1", 7), (90, "line 1", 2)], [(20, 5)])
    [(10, 7), (90, 7)]
    >>> wanted_over_time([(10, "line 1", 7), (10, "line 2", 3)], [])
    [(10, 10)]
    """
    steps: list[tuple[int, float]] = []
    picked_before, wishes, opened = 0.0, {}, 0
    for at, line, quantity in sorted(openings, key=lambda opening: opening[0]):
        if line in wishes and any(opened <= tried < at for tried, _ in tries):
            picked_before, wishes = sum(picked for tried, picked in tries if tried < at), {}
        wishes[line], opened = quantity, at
        total = round(picked_before + sum(wishes.values()), 3)
        if steps and steps[-1][0] == at:
            steps.pop()
        steps.append((at, int(total) if total == int(total) else total))
    return steps


def _flat_in(steps: list[tuple[int, float]], night: Night) -> list[float]:
    """The steps that fall in the night, flat, from its start.

    >>> _flat_in([(5, 1), (12, 2)], Night(10, 20))
    [2, 2]
    """
    return [part for at, value in steps if night.has(at) for part in (at - night.start, value)]


def _tries_of(scans: Iterable[Scan]) -> dict[tuple[str, str], list[tuple[int, float]]]:
    """Every try to pick, by delivery and item, with what was taken.

    >>> dict(_tries_of([Scan(5, "pick", item="10", qty=2, delivery="90001"), Scan(9, "empty", item="10", qty=4, delivery="90001")]))
    {('90001', '10'): [(5, 2), (9, 0)]}
    """
    tries: dict[tuple[str, str], list] = defaultdict(list)
    for scan in scans:
        if scan.delivery and scan.item and scan.kind in ("pick", "empty"):
            tries[scan.delivery, scan.item].append((scan.at, (scan.qty or 0) if scan.kind == "pick" else 0))
    return tries


def lines_in(openings: list[ListLine], scans: Iterable[Scan], night: Night) -> list[list]:
    """The order lines first seen in the night: [delivery, item, place, wanted, unit, at, picked].
    Lines of one delivery for the same item are one, because a pick does not say which it was for.

    >>> line = ListLine(150, "90001", "1", ("o", "1", "0"), "10", 4, "40", "A01A", "EA")
    >>> lines_in([line], [Scan(160, "pick", "A01A", "10", 4, delivery="90001")], Night(100, 200))
    [['90001', '10', 'A01A', [50, 4], 'EA', 50, [60, 4]]]
    """
    tries = _tries_of(scans)
    wishes: dict[tuple, list[ListLine]] = defaultdict(list)
    for line in openings:
        wishes[line.delivery, line.item].append(line)
    rows = []
    for (delivery, item), found in wishes.items():
        first = found[0]
        if night.has(first.at):
            tried = tries[delivery, item]
            wanted = wanted_over_time([(line.at, line.order_line, line.wanted) for line in found], tried)
            rows.append([delivery, item, first.place, _flat_in(wanted, night), first.unit, first.at - night.start,
                         _flat_in(tried, night)])
    return rows


def lists_in(openings: list[ListLine], night: Night) -> list[list]:
    """The pick lists of the night, each in walking order: [delivery, number, at, [place, item, ...]].
    One opened shortly before noon is picked in this night, so its time may be negative.

    >>> line = lambda item, place: ListLine(90, "90001", "2", ("o", item, "0"), item, 4, "40", place, "EA")
    >>> lists_in([line("ham", "B02A"), line("ale", "A01A")], Night(100, 200))
    [['90001', '2', -10, ['A01A', 'ale', 'B02A', 'ham']]]
    """
    opened: dict[tuple[str, str], int] = {}
    places: dict[tuple[str, str], set] = defaultdict(set)
    for line in openings:
        opened.setdefault((line.delivery, line.list_no), line.at)
        places[line.delivery, line.list_no].add((line.place, line.item))
    return [[delivery, no, at - night.start, [part for stop in sorted(places[delivery, no]) for part in stop]]
            for (delivery, no), at in opened.items() if night.start - OPENED_EARLY <= at < night.end]
