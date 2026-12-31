"""The stock of each place over time (chunk 426).

The WMS shows a balance only when somebody asks for it. Between two balances the stock is worked
out: the last balance shown, then every pick, move, receipt, waste and count correction after it.
"""

from __future__ import annotations

from bisect import bisect_right
from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass

from app.services.floor.night import Night
from app.services.floor.scans import Scan

Steps = list[tuple[int, float | None]]
PlaceItem = tuple[str, str]


@dataclass(frozen=True, slots=True)
class Balance:
    """What the WMS said it held of an item at a place."""

    at: int
    item: str
    place: str
    stock: float


#: When a place was counted, what was found, and what the WMS held of that batch.
Count = tuple[int, float, float | None]
#: What a moment is, in the order they count within one second.
READING, CHANGE, COUNT = range(3)
#: A count sends one record for each batch of an item at a place, within this many seconds.
ONE_COUNT = 1


def ledger(readings: Iterable[tuple[int, float]], changes: Iterable[tuple[int, float | None]],
           counts: Iterable[Count] = ()) -> Steps:
    """Stock over time at one place: each reading is trusted, changes are added until the next one.
    A change of None is an unknown quantity, so the stock is not known until the next reading.

    >>> ledger([(100, 20)], [(50, -1), (200, -5), (300, 8)])
    [(100, 20), (200, 15), (300, 23)]
    >>> ledger([(100, 20), (200, 14)], [(198, -5)])
    [(100, 20), (198, 15), (200, 14)]
    >>> ledger([(200, 25)], [(50, -3), (100, 25), (300, -25)])
    [(100, 25), (200, 25), (300, 0)]
    >>> ledger([(200, 51)], [(100, None), (150, -3), (300, -34)])
    [(100, None), (200, 51), (300, 17)]
    >>> ledger([(100, 8)], [(100, -4), (103, -1)])
    [(100, 8), (100, 4), (103, 3)]
    >>> ledger([], [(50, 20)], [(60, 4, 6)]), ledger([], [], [(60, 4, 6)])
    ([(50, 20), (60, 18)], [(60, 4)])
    >>> ledger([], [], [(60, 10, 10), (60, 2, 2), (61, 1, 1), (70, 3, 2)])
    [(60, 10), (60, 12), (61, 13), (70, 14)]
    >>> ledger([(50, 20)], [], [(60, 10, 10), (60, 2, 2)])
    [(50, 20), (60, 20), (60, 20)]
    """
    # Step 1: One line of time; a change in the same second as a reading comes after it, because the
    # handheld shows the balance first and confirms the pick a few seconds later. Measured on a week
    # of live calls: 723 picks within 10 seconds of a reading were not in it yet, 5 were
    moments = [(at, READING, value) for at, value in readings] + [(at, CHANGE, value) for at, value in changes]
    moments += [(at, COUNT, (found, held)) for at, found, held in counts]
    steps: Steps = []
    stock, is_unsure = None, False
    #: The moment a count stood for a stock nobody knew, while its other batches may still follow
    stood_at: int | None = None
    for at, what, value in sorted(moments, key=lambda moment: moment[:2]):
        # Step 2: A count sends one record per batch. Where nothing was known the batches counted
        # together are the stock, so each one after the first adds to it; taken as a correction it
        # would add nothing, and which batch came first would decide the stock (chunk 430). Measured
        # on live calls: a balance of 20, a pick of 2, then a count of 6 and 12
        is_same_count = what == COUNT and stood_at is not None and at - stood_at <= ONE_COUNT
        after = (round(stock + value[0], 3), False) if is_same_count else _after(stock, is_unsure, what, value)
        if not is_same_count:
            stood_at = at if what == COUNT and stock is None and after is not None else None
        if after is not None:
            stock, is_unsure = after
            steps.append((at, stock))
    return steps


def _after(stock: float | None, is_unsure: bool, what: int, value) -> tuple[float | None, bool] | None:
    """The stock after one moment and whether it is unsure, or None when the moment tells nothing.

    >>> _after(20, False, CHANGE, -5), _after(20, False, CHANGE, None), _after(None, True, READING, 8)
    ((15, False), (None, True), (8, False))
    >>> _after(None, False, CHANGE, -5) is None, _after(None, True, COUNT, (4, 6)) is None
    (True, True)
    """
    if what == READING:
        return value, False
    if is_unsure:
        return None
    if what == COUNT:
        value = _counted(stock, *value)
    if value is None:
        return None, True
    # A pick from a place nobody read says nothing about what is left there, a count does
    if stock is None and value <= 0 and what == CHANGE:
        return None
    return max(0, round((stock or 0) + value, 3)), False


def _counted(stock: float | None, found: float, held: float | None) -> float:
    """What a count says: a change of a known stock, because a count sees one batch and the others
    are still there; the stock itself where nothing is known.

    >>> _counted(20, 4, 6), _counted(None, 4, 6), _counted(20, 4, None)
    (-2, 4, 0)
    """
    if stock is None:
        return found
    return round(found - held, 3) if held is not None else 0


def in_night(steps: Steps, night: Night) -> list[float | None]:
    """The part of a ledger one night needs, flat: what was known at its start, then each change.

    >>> in_night([(5, 20), (12, 15), (14, 15), (30, 9)], Night(10, 20))
    [0, 20, 2, 15]
    """
    first = bisect_right(steps, night.start, key=lambda step: step[0]) - 1
    kept: Steps = [(0, steps[first][1])] if first >= 0 else []
    for at, value in steps[first + 1:]:
        if at < night.end and (not kept or kept[-1][1] != value):
            kept.append((at - night.start, value))
    return [part for step in kept for part in step]


def _changes_of(scan: Scan, factors: Mapping[PlaceItem, float]) -> list[tuple[str, float | None]]:
    """What one scan did to the stock, place by place.

    >>> _changes_of(Scan(1, "move", "A01A", "10", 4, to="B01A"), {})
    [('A01A', -4), ('B01A', 4)]
    >>> _changes_of(Scan(1, "receipt", "IN", "10", 2, unit="CS"), {("10", "CS"): 12})
    [('IN', 24)]
    >>> _changes_of(Scan(1, "receipt", "IN", "10", 2, unit="CS"), {})
    [('IN', None)]
    """
    if not scan.place or not scan.item:
        return []
    if scan.kind == "receipt":
        # Receipts are booked in cases and stock in single units; a guessed case size would show a
        # shortage that is not there, so an unknown one leaves the stock unknown
        factor = factors.get((scan.item, scan.unit or ""))
        return [(scan.place, round(scan.qty * factor, 3) if scan.qty is not None and factor else None)]
    if scan.qty is None or scan.kind not in ("pick", "move", "waste"):
        return []
    taken = [(scan.place, -scan.qty)]
    return [*taken, (scan.to, scan.qty)] if scan.kind == "move" and scan.to else taken


def ledgers_of(balances: Iterable[Balance], scans: Iterable[Scan],
               factors: Mapping[PlaceItem, float]) -> dict[PlaceItem, Steps]:
    """The stock of every (place, item) anybody read, counted or filled.

    >>> ledgers_of([Balance(5, "10", "A01A", 20)], [Scan(20, "pick", "A01A", "10", 3)], {})
    {('A01A', '10'): [(5, 20), (20, 17)]}
    >>> ledgers_of([], [Scan(9, "count", "A01A", "10", 4, system=6)], {})
    {('A01A', '10'): [(9, 4)]}
    >>> ledgers_of([Balance(5, "10", "A01A", 20)], [Scan(15, "count", "A01A", "10", 4, system=6)], {})
    {('A01A', '10'): [(5, 20), (15, 18)]}
    """
    readings: dict[PlaceItem, Steps] = defaultdict(list)
    changes: dict[PlaceItem, Steps] = defaultdict(list)
    for one in balances:
        readings[one.place, one.item].append((one.at, one.stock))
    counts: dict[PlaceItem, list[Count]] = defaultdict(list)
    for scan in scans:
        for place, change in _changes_of(scan, factors):
            changes[place, scan.item].append((scan.at, change))
        if scan.kind == "count" and scan.place and scan.item and scan.qty is not None:
            counts[scan.place, scan.item].append((scan.at, scan.qty, scan.system))
    keys = sorted(readings.keys() | changes.keys() | counts.keys())
    ledgers = {key: ledger(readings[key], changes[key], counts[key]) for key in keys}
    return {key: steps for key, steps in ledgers.items() if steps}
