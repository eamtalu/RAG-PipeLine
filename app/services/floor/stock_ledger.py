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


def ledger(readings: Iterable[tuple[int, float]], changes: Iterable[tuple[int, float | None]]) -> Steps:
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
    """
    steps: Steps = []
    stock: float | None = None
    is_unsure = False
    # Step 1: One line of time; a change in the same second as a reading comes after it, because the
    # handheld shows the balance first and confirms the pick a few seconds later. Measured on a week
    # of live calls: 723 picks within 10 seconds of a reading were not in it yet, 5 were
    moments = [(at, 0, value) for at, value in readings] + [(at, 1, value) for at, value in changes]
    for at, is_change, value in sorted(moments, key=lambda moment: moment[:2]):
        if not is_change:
            stock, is_unsure = value, False
        elif is_unsure:
            continue
        elif value is None:
            stock, is_unsure = None, True
        elif stock is None and value <= 0:
            # a pick from a place nobody read says nothing about what is left there
            continue
        else:
            stock = max(0, round((stock or 0) + value, 3))
        steps.append((at, stock))
    return steps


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
    first_read = {key: min(at for at, _ in found) for key, found in readings.items()}
    for scan in scans:
        for place, change in _changes_of(scan, factors):
            changes[place, scan.item].append((scan.at, change))
        if scan.kind == "count" and scan.place and scan.item and scan.qty is not None:
            _add_count(scan, readings, changes, first_read)
    ledgers = {key: ledger(readings[key], changes[key]) for key in sorted(readings.keys() | changes.keys())}
    return {key: steps for key, steps in ledgers.items() if steps}


def _add_count(scan: Scan, readings: dict[PlaceItem, Steps], changes: dict[PlaceItem, Steps],
               first_read: Mapping[PlaceItem, int]) -> None:
    """A count sees one batch, so it corrects a known stock, but stands for the stock only where
    nothing else is known; otherwise the other batches would vanish.

    (counted 4 of 6, a balance known) -> a change of -2 ; (no balance known yet) -> a reading of 4
    """
    key = (scan.place, scan.item)
    if scan.at < first_read.get(key, float("inf")):
        readings[key].append((scan.at, scan.qty))
    elif scan.system is not None:
        changes[key].append((scan.at, round(scan.qty - scan.system, 3)))
