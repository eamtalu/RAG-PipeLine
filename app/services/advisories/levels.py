"""How serious a stock issue is: the limits per unit and the rule that turns a gap into a level.

Chunk 335 (Issues severity program, owner 14 Dec 2026). A count gap used to be judged by its share
of the balance alone, so 2 kg of loose apples (50%) ranked above 40 missing cases (20%). It is now
judged by its size in the item's basic unit, which the "item description" lookup learns from the
live balance calls: a case (CS), an each (EA) or a kilogram (KG). Every level carries the sentence
that explains it, so the page can say why a row is high without reading the rule back.

Items short on several releases are raised from 5 releases in 7 days and levelled by how many.
The limits here are the defaults every site starts with; the stock agent hands in a site's own.
Pure: no database, no clock. Used by `agents/stock.py`.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

HIGH, MEDIUM, LOW = "high", "medium", "low"
#: A gap smaller than this is the WMS rounding a kilogram, not stock: live data had a location
#: "counted empty" with 0.000001 kg on the system, raised as high.
DUST = Decimal("0.01")
#: Where high and medium start, per basic unit, in that unit; below medium is low.
COUNT_LIMITS: dict[str, tuple[Decimal, Decimal]] = {
    "CS": (Decimal("2"), Decimal("1")),
    "EA": (Decimal("12"), Decimal("4")),
    "KG": (Decimal("10"), Decimal("2")),
}
#: Where high and medium start, in releases short over the last 7 days. Below medium an item
#: is not raised (owner 15 Dec 2026): 3 or 4 short releases belong in a report, not the queue.
RELEASE_BANDS: tuple[int, int] = (10, 5)
#: The unit as a person reads it after a number.
UNIT_WORDS = {"CS": ("case", "cases"), "EA": ("each", "each"), "KG": ("kg", "kg")}
#: The noise floor: below the high limit a gap under a tenth of the balance is not raised, and a
#: low one under 2 units neither (one missing case of four is not noise; 2.8 kg of 161 kg is).
MIN_GAP_UNITS = Decimal("2")
MIN_GAP_SHARE = Decimal("0.10")
#: A high gap must also be this share of the balance (chunk 339, owner 15 Dec 2026): 13 lemons
#: short of 1,353 is counting error on a big balance, while 10.5 kg on 193.5 kg is not.
MIN_HIGH_SHARE = Decimal("0.02")


@dataclass(frozen=True)
class Level:
    """A level and the sentence that says why, as the page shows it under the row."""

    severity: str
    reason: str


def amount(value: Decimal, unit: str | None) -> str:
    """A quantity in its unit, as a person reads it.

    >>> amount(Decimal("2"), "CS"), amount(Decimal("1"), "CS"), amount(Decimal("2.50"), "KG")
    ('2 cases', '1 case', '2.5 kg')
    >>> amount(Decimal("3"), None), amount(Decimal("12"), "EA")
    ('3 units', '12 each')
    """
    text = format(value.normalize(), "f")
    one, many = UNIT_WORDS.get(unit or "", ("unit", "units"))
    return f"{text} {one if value == 1 else many}"


def _is_noise(gap: Decimal, balance: Decimal) -> bool:
    share = abs(gap) / balance if balance > 0 else None
    return abs(gap) < MIN_GAP_UNITS or (share is not None and share < MIN_GAP_SHARE)


def count_level(counted: Decimal, balance: Decimal, unit: str | None,
                limits: dict[str, tuple[Decimal, Decimal]] | None = None) -> Level | None:
    """The level of a count gap in the item's basic unit, or None when it is not an issue.

    >>> count_level(Decimal("8"), Decimal("10"), "CS")
    Level(severity='high', reason='High: 2 cases or more, and 2% of the balance or more')
    >>> count_level(Decimal("1340"), Decimal("1353"), "EA") is None
    True
    >>> count_level(Decimal("8"), Decimal("10"), "KG")
    Level(severity='medium', reason='Medium: from 2 kg, under 10 kg')
    >>> count_level(Decimal("158"), Decimal("160.8"), "KG") is None
    True
    >>> count_level(Decimal("7"), Decimal("10"), "EA")
    Level(severity='low', reason='Low: under 4 each')
    >>> count_level(Decimal("0"), Decimal("0.000001"), "KG") is None
    True
    >>> count_level(Decimal("0"), Decimal("3"), "EA")
    Level(severity='medium', reason='Medium: counted empty, the system had 3 each, under 4 each')
    >>> count_level(Decimal("0"), Decimal("6"), "EA")
    Level(severity='high', reason='High: counted empty, the system has 6 each')
    >>> count_level(Decimal("0"), Decimal("2"), None)
    Level(severity='medium', reason='Medium: counted empty, unit unknown, so the size cannot be judged')
    >>> count_level(Decimal("2"), Decimal("8"), None)
    Level(severity='medium', reason='Medium at most: the unit of this item is not known')
    """
    limits = COUNT_LIMITS if limits is None else limits
    gap = counted - balance
    # Step 1: Drop rounding dust before anything else, otherwise a kilogram's last decimal on
    # the system makes an empty location look like missing stock
    if abs(gap) < DUST:
        return None
    # Step 2: An empty location is always raised, because every pick sent there comes back short;
    # it is high from the unit's medium limit and medium below it (owner 15 Dec 2026), so 0.2 kg
    # expected and none found is investigated without the urgency of 2 kg or more. Without a
    # known unit the size cannot be judged, so it is medium and says so: missing data is not
    # proof of urgency (owner 15 Dec 2026)
    if counted == 0 and balance >= DUST:
        if unit not in limits:
            return Level(MEDIUM, "Medium: counted empty, unit unknown, so the size cannot be judged")
        if balance < limits[unit][1]:
            return Level(MEDIUM, f"Medium: counted empty, the system had {amount(balance, unit)}, "
                                 f"under {amount(limits[unit][1], unit)}")
        return Level(HIGH, f"High: counted empty, the system has {amount(balance, unit)}")
    # Step 3: Without a known unit the size cannot be judged, so keep the old noise floor and go
    # no higher than medium rather than guess
    if unit not in limits:
        if _is_noise(gap, balance):
            return None
        return Level(MEDIUM, "Medium at most: the unit of this item is not known")
    # Step 4: Judge the size in the item's own unit, and its share of the balance too, because a
    # big balance carries a big counting error: high needs 2% of the balance (chunk 339), so 13
    # lemons of 1,353 is not raised; medium and low need a tenth (chunk 337), so 2.8 kg on 161 kg
    # of squash is not raised; and a small gap under the old noise floor is not raised, so the
    # list does not fill with one-each differences
    high, medium = limits[unit]
    size = abs(gap)
    share = size / balance if balance > 0 else None
    if share is not None and share < MIN_HIGH_SHARE:
        return None
    if size >= high:
        return Level(HIGH, f"High: {amount(high, unit)} or more, and 2% of the balance or more")
    if share is not None and share < MIN_GAP_SHARE:
        return None
    if size >= medium:
        return Level(MEDIUM, f"Medium: from {amount(medium, unit)}, under {amount(high, unit)}")
    if _is_noise(gap, balance):
        return None
    return Level(LOW, f"Low: under {amount(medium, unit)}")


def release_level(releases: int, bands: tuple[int, int] = RELEASE_BANDS) -> Level | None:
    """The level of an item short on several releases this week, or None below the medium band.

    >>> release_level(26), release_level(5)
    (Level(severity='high', reason='High: short on 10 releases or more'), \
Level(severity='medium', reason='Medium: short on 5 to 9 releases'))
    >>> release_level(4) is None
    True
    """
    high, medium = bands
    if releases >= high:
        return Level(HIGH, f"High: short on {high} releases or more")
    if releases >= medium:
        return Level(MEDIUM, f"Medium: short on {medium} to {high - 1} releases")
    return None
