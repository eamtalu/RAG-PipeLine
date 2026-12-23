"""Each item's basic unit (EA, KG, CS) from the item list, by company: the one place the unit of
an item is read, for the Stock page's gaps (chunk 335) and the fill-rate report's shortages per
unit (chunk 419).

An item number is a company's own, so the unit is asked per company: another company's unit for
the same number would judge a quantity in the wrong unit (chunk 292).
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


async def units_of(db: AsyncSession, customer_code: str,
                   items: Iterable[tuple[str | None, str]], at: datetime) -> dict[tuple, str]:
    """The basic unit of each (company, item) as at `at`, upper case; unknown items are absent.

    ({("915", "104568"), ("920", "104568")}, lookup knows 915's 104568 = kg) ->
    {("915", "104568"): "KG"}
    """
    by_company: dict[str | None, set[str]] = {}
    for company, item in items:
        if item is not None:
            by_company.setdefault(company, set()).add(str(item))
    out: dict[tuple, str] = {}
    # Step 1: Ask per company, because an item number is a company's own and another company's
    # unit for the same number would judge the quantity in the wrong unit
    for company, numbers in by_company.items():
        resolver = await lookup_store.resolver(db, customer_code, {DESCRIPTION_LOOKUP: numbers},
                                               attributes=[(DESCRIPTION_LOOKUP, UNIT_ATTRIBUTE)],
                                               company=company)
        for item in numbers:
            unit = resolver.value(DESCRIPTION_LOOKUP, item, UNIT_ATTRIBUTE, at)
            if unit and unit.strip():
                out[(company, item)] = unit.strip().upper()
    return out
