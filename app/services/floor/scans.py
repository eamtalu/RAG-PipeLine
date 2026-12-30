"""One handheld scan, and a night of scans packed small enough for one mirrored row."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, replace

from app.services.floor.night import Night

#: The columns of a packed scan. The ones often empty stand last, because an empty end is cut off.
FIELDS = ("at", "kind", "place", "item", "qty", "who", "delivery", "box", "lane", "to", "system", "what", "reason")
#: Columns whose words repeat; the row holds each word once and the scan its number.
SHARED = ("kind", "place", "item", "who", "delivery", "lane", "to", "what", "reason")


@dataclass(frozen=True, slots=True)
class Scan:
    """What one call of a handheld did. Only the fields its kind has are set."""

    at: int
    #: pick, empty (wanted, nothing taken), count, move, waste, receipt, load or fail
    kind: str
    place: str | None = None
    item: str | None = None
    qty: float | None = None
    #: The person's sign-in here; `with_names` puts the name in its place for the page.
    who: str | None = None
    delivery: str | None = None
    box: str | None = None
    lane: str | None = None
    to: str | None = None
    #: What the WMS held when a place was counted.
    system: float | None = None
    #: The call that failed, and what the WMS answered.
    what: str | None = None
    reason: str | None = None
    #: The unit a receipt was booked in; it is needed for the stock and not sent to the page.
    unit: str | None = None
    #: The person's name, when the call carried it.
    name: str | None = None


def amount(text: object) -> float | None:
    """A quantity from the WMS, or None when it is missing or not a number.

    >>> amount("12.500000"), amount("8"), amount(""), amount(None), amount("NaN")
    (12.5, 8, None, None, None)
    """
    try:
        value = round(float(text), 3)  # type: ignore[arg-type]
        return int(value) if value == int(value) else value
    except (TypeError, ValueError, OverflowError):
        return None


def delivery_of(box: str | None) -> str | None:
    """The delivery a box belongs to, read from its label.

    >>> delivery_of("90001/1-5"), delivery_of(""), delivery_of(None)
    ('90001', None, None)
    """
    return (box or "").split("/")[0] or None


def with_names(scans: Iterable[Scan]) -> list[Scan]:
    """The scans with each person under one name. Some calls carry only the sign-in, and one person
    under two names would be two people on the map.

    >>> [s.who for s in with_names([Scan(1, "pick", who="AREED"), Scan(2, "load", who="AREED", name="Ann Reed")])]
    ['Ann Reed', 'Ann Reed']
    """
    held = list(scans)
    names = {scan.who: scan.name for scan in held if scan.who and scan.name}
    return [replace(scan, who=names[scan.who]) if scan.who in names else scan for scan in held]


class NameKeeper:
    """Keeps each scan's named twin between passes (chunk 427), so a pass names only the scans that
    are new. Naming a month of scans again took most of a second in every pass."""

    def __init__(self) -> None:
        self._names: dict[str, str] = {}
        #: By the scan's identity, with the scan itself, so an identity used again is never trusted.
        self._twins: dict[int, tuple[Scan, Scan]] = {}

    def named(self, scans: Iterable[Scan]) -> list[Scan]:
        """The scans as `with_names` gives them; a scan named in the pass before keeps its twin.

        >>> keeper, old = NameKeeper(), [Scan(1, "pick", who="AREED"), Scan(2, "load", who="AREED", name="Ann Reed")]
        >>> first = keeper.named(old)
        >>> [s.who for s in first], keeper.named(old)[0] is first[0]
        (['Ann Reed', 'Ann Reed'], True)
        """
        held = list(scans)
        names = {scan.who: scan.name for scan in held if scan.who and scan.name}
        # Step 1: Forget every twin when the names changed, because one name seen for the first
        # time belongs on that person's earlier scans too
        kept = self._twins if names == self._names else {}
        twins: dict[int, tuple[Scan, Scan]] = {}
        for scan in held:
            known = kept.get(id(scan))
            twin = known[1] if known is not None and known[0] is scan else (
                replace(scan, who=names[scan.who]) if scan.who in names else scan)
            twins[id(scan)] = (scan, twin)
        # Step 2: Keep the twins of these scans only, otherwise those of scans long gone would pile up
        self._names, self._twins = names, twins
        return [twins[id(scan)][1] for scan in held]


def short_names(names: Iterable[str]) -> dict[str, str]:
    """A name short enough for the map: the first name, with more of it when two people share it.

    >>> short_names(["Ann Reed", "Tom Hall", "Tom Hill", "Tom Park", "PICKER1"])
    {'Ann Reed': 'Ann', 'PICKER1': 'PICKER1', 'Tom Hall': 'Tom Hall', 'Tom Hill': 'Tom Hill', 'Tom Park': 'Tom P'}
    """
    people = sorted({name for name in names if name.strip()})
    first = {name: name.split()[0] for name in people}
    initial = {name: " ".join([first[name], *(part[0] for part in name.split()[1:][-1:])]) for name in people}
    # Step 1: Take the first of the three forms nobody shares, otherwise two people on the map
    # would carry the same label
    short = {}
    for name in people:
        forms = (form for form in (first, initial) if list(form.values()).count(form[name]) == 1)
        short[name] = next((form[name] for form in forms), name)
    return short


def pack(scans: list[Scan], night: Night) -> tuple[list[str], list[list]]:
    """A night's scans as short rows, with each repeated word held once.

    >>> pack([Scan(105, "pick", "A01A", "10", 2), Scan(109, "count", "A01A")], Night(100, 200))
    (['pick', 'A01A', '10', 'count'], [[5, 0, 1, 2, 2], [9, 3, 1]])
    """
    words: dict[str, int] = {}
    rows = []
    for scan in scans:
        if not night.has(scan.at):
            continue
        row = [scan.at - night.start]
        for field in FIELDS[1:]:
            value = getattr(scan, field)
            row.append(words.setdefault(value, len(words)) if value is not None and field in SHARED else value)
        # Step 1: Cut the empty end, because most scans fill half the columns and a row has a limit
        while row[-1] is None:
            row.pop()
        rows.append(row)
    return list(words), rows
