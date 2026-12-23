"""Each item's basic unit (EA, KG, CS) from the item list, by company and as at a moment: the one
place the unit of an item is read, for the Stock page's gaps (chunk 335) and the fill-rate
report's quantities per unit (chunk 419).

An item number is a company's own, so the unit is asked per company: another company's unit for
the same number would judge a quantity in the wrong unit (chunk 292). A unit is read as at each
line's own time, because an item can move from CS to EA during a week and a Monday shortage in CS
must never be labelled EA (review of chunk 419). The items are asked in batches, so a window with
tens of thousands of items stays under the database's limit on bound parameters.
"""

from __future__ import annotations

from datetime import datetime
from typing import Iterable

from sqlalchemy.ext.asyncio import AsyncSession

from app.services.analytics import lookup_store

#: the lookup that names items, and its attribute holding the basic unit (learned from the live
#: balance calls, chunk 335)
DESCRIPTION_LOOKUP = "item description"
UNIT_ATTRIBUTE = "basic_uom"
#: the most items one lookup read binds; asyncpg allows 32,767 parameters in one statement
BATCH = 5_000


class UnitReader:
    """The units of a known set of (company, item), answerable as at any moment."""

    def __init__(self, resolvers: dict[tuple, object]) -> None:
        self._resolvers = resolvers

    def changes(self, company: str | None, item, start: datetime, end: datetime) -> list:
        """The moments inside (start, end) where the item's unit can change, in order; empty
        when one unit (or none) holds for the whole window.

        (salt CS until Wed 12:00, EA after; Mon..Sun) -> [Wed 12:00] ; (milk EA all week) -> []
        """
        resolver = self._resolvers.get((company, str(item)))
        if resolver is None:
            return []
        periods = resolver.periods.get((DESCRIPTION_LOOKUP, str(item), UNIT_ATTRIBUTE)) or []
        edges = {edge for period in periods for edge in (period.valid_from, period.valid_to)
                 if edge is not None and start < edge < end}
        return sorted(edges)

    def unit(self, company: str | None, item, at: datetime) -> str | None:
        """The item's unit as at `at`, upper case; None when the item list has none then.

        (("915", "104568"), Monday) -> "CS" ; (same item, Friday after the change) -> "EA"
        """
        if item is None:
            return None
        resolver = self._resolvers.get((company, str(item)))
        if resolver is None:
            return None
        value = resolver.value(DESCRIPTION_LOOKUP, str(item), UNIT_ATTRIBUTE, at)
        return value.strip().upper() if value and value.strip() else None


async def unit_reader(db: AsyncSession, customer_code: str,
                      items: Iterable[tuple[str | None, object]]) -> UnitReader:
    """A reader of the given items' units, read in one pass of batched lookups.

    ({("915", "104568")}, the item list knows it as KG) -> reader whose unit(...) is "KG"
    """
    by_company: dict[str | None, set[str]] = {}
    for company, item in items:
        if item is not None:
            by_company.setdefault(company, set()).add(str(item))
    resolvers: dict[tuple, object] = {}
    # Step 1: Ask per company, because an item number is a company's own, and in batches, so a
    # large window never binds more parameters than one statement may hold
    for company, numbers in by_company.items():
        ordered = sorted(numbers)
        for first in range(0, len(ordered), BATCH):
            batch = ordered[first:first + BATCH]
            resolver = await lookup_store.resolver(
                db, customer_code, {DESCRIPTION_LOOKUP: set(batch)},
                attributes=[(DESCRIPTION_LOOKUP, UNIT_ATTRIBUTE)], company=company)
            resolvers.update({(company, item): resolver for item in batch})
    return UnitReader(resolvers)


async def units_of(db: AsyncSession, customer_code: str,
                   items: Iterable[tuple[str | None, object]], at: datetime) -> dict[tuple, str]:
    """The basic unit of each (company, item) as at one moment; unknown items are absent.

    ({("915", "104568"), ("920", "104568")}, lookup knows 915's 104568 = kg) ->
    {("915", "104568"): "KG"}
    """
    wanted = {(company, str(item)) for company, item in items if item is not None}
    reader = await unit_reader(db, customer_code, wanted)
    out = {}
    for company, item in wanted:
        unit = reader.unit(company, item, at)
        if unit:
            out[(company, item)] = unit
    return out
