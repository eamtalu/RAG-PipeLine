"""What was known of each place before a night, and the nights before it in short form (chunk 426)."""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from collections.abc import Iterable

from app.services.floor.night import DAY, Night
from app.services.floor.scans import Scan

#: Waste older than this says nothing about a place today.
WASTE_DAYS = 7
ITEMS_PER_PLACE = 6
#: A step back within this time belongs to one walk; after it, the person came from elsewhere.
ONE_WALK = 600
TEN_MINUTES = 600
NIGHTS_SHOWN = 7
#: A night with less than this share of the busiest one's picks (a Saturday) is not a usual night.
QUIET_SHARE = 0.25
RACK_PLACE = re.compile(r"[A-Z]\d{2}[A-Z]")


def places_before(scans: Iterable[Scan], night: Night) -> list[list]:
    """Each place touched before the night: [code, picks, last pick, last count, [waste], [[item, picks]]],
    with times in seconds from the night's start, so they are negative.

    >>> places_before([Scan(50, "pick", "A01A", "10"), Scan(60, "count", "A01A", "12"), Scan(150, "pick", "A01A")],
    ...               Night(100, 200))
    [['A01A', 1, -50, -40, [], [['10', 1], ['12', 0]]]]
    """
    found: dict[str, dict] = defaultdict(lambda: {"pick": None, "count": None, "waste": [], "picks": 0, "items": Counter()})
    for scan in scans:
        if scan.at >= night.start or not scan.place or scan.kind not in ("pick", "count", "waste"):
            continue
        place, at = found[scan.place], scan.at - night.start
        if scan.kind == "waste":
            place["waste"] += [at] if at > -WASTE_DAYS * DAY else []
            continue
        place[scan.kind] = at
        place["picks"] += scan.kind == "pick"
        if scan.item:
            # a place that is only counted still holds the item, so it is named with no picks
            place["items"][scan.item] += scan.kind == "pick"
    return [[code, place["picks"], place["pick"], place["count"], place["waste"],
             [list(pair) for pair in place["items"].most_common(ITEMS_PER_PLACE)]]
            for code, place in sorted(found.items())]


def walk_backs(scans: Iterable[Scan]) -> dict[str, int]:
    """How often pickers stepped back to an earlier row inside one delivery, by pair of rows. The
    walk follows the rows in order, so A after H is a step back.

    >>> pick = lambda at, place: Scan(at, "pick", place, who="Ann Reed", delivery="90001")
    >>> walk_backs([pick(0, "H02A"), pick(60, "A03B"), pick(90, "B01A")])
    {'HA': 1}
    """
    last: dict[tuple, Scan] = {}
    backs: Counter = Counter()
    for scan in scans:
        if scan.kind != "pick" or not RACK_PLACE.fullmatch(scan.place or ""):
            continue
        walker = (scan.who, scan.delivery)
        before = last.get(walker)
        last[walker] = scan
        if before and scan.at - before.at <= ONE_WALK and scan.place[0] < before.place[0]:
            backs[before.place[0] + scan.place[0]] += 1
    return dict(backs)


def earlier_nights(scans: list[Scan], nights: list[Night]) -> list[dict]:
    """The usual nights among these, oldest first, each as its picks per ten minutes, the places
    found empty and the steps back.

    >>> [n["start"] for n in earlier_nights([Scan(5, "pick", "A01A"), Scan(105, "pick", "A01A")],
    ...                                     [Night(0, 100), Night(100, 200), Night(200, 300)])]
    [0, 100]
    """
    by_night = [(night, [scan for scan in scans if night.has(scan.at)]) for night in nights]
    picks = [sum(scan.kind == "pick" for scan in mine) for _, mine in by_night]
    # Step 1: Leave out the quiet nights, otherwise "usual by now" would sink with every Saturday
    least = max(1, max(picks, default=0) * QUIET_SHARE)
    usual = [pair for pair, count in zip(by_night, picks, strict=True) if count >= least]
    return [_in_short(night, mine) for night, mine in usual][-NIGHTS_SHOWN:]


def _in_short(night: Night, scans: list[Scan]) -> dict:
    slots = [0] * ((night.end - night.start + TEN_MINUTES - 1) // TEN_MINUTES)
    for scan in scans:
        slots[(scan.at - night.start) // TEN_MINUTES] += scan.kind == "pick"
    return {"start": night.start, "picks": slots, "backs": walk_backs(scans),
            "empties": [scan.place for scan in scans if scan.kind == "empty" and scan.place]}
