"""The stock gaps and items the level rules did not raise, kept per data space (chunk 336).

The stock agent hands them back beside its findings; the runner replaces a kind's list after each
run that read that kind whole, and keeps the last list when the read was cut off or failed, as
chunk 340 keeps the open issues. Read by level_mirror.py for each site's LEVELS row.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable
from dataclasses import dataclass, field
from datetime import datetime

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.persistence.models.advisory import StockNotRaised


@dataclass(frozen=True)
class Hidden:
    """One gap or item the rules hid, and why, as the agent judged it."""

    kind: str
    site_id: str | None
    item: str
    location: str | None
    reason: str
    nearness: float
    figures: dict = field(default_factory=dict)


async def replace(db: AsyncSession, customer_code: str, hidden: Iterable[Hidden], *, now: datetime,
                  keep_kinds: Collection[str] = frozenset()) -> int:
    """Replace the list of every kind not in `keep_kinds`; how many rows were written. The caller commits.

    (count read whole, release read cut) -> the count gaps replaced, the release items kept as they were
    """
    rows = [h for h in hidden if h.kind not in keep_kinds]
    kinds = {h.kind for h in rows} | ({"count_gap", "chronic_short"} - set(keep_kinds))
    # Step 1: Drop the kinds this run read whole, even when none is hidden now, so a list empties
    await db.execute(delete(StockNotRaised).where(StockNotRaised.customer_code == customer_code,
                                                  StockNotRaised.kind.in_(sorted(kinds))))
    db.add_all([StockNotRaised(customer_code=customer_code, site_id=h.site_id, kind=h.kind, item_number=h.item,
                               location=h.location, figures=h.figures, reason=h.reason[:240],
                               nearness=h.nearness, judged_at=now) for h in rows])
    await db.flush()
    return len(rows)


async def for_site(db: AsyncSession, customer_code: str, site_id: str, *, limit: int) -> tuple[list[StockNotRaised], int]:
    """A site's hidden gaps and items, nearest to the line first, at most `limit`, and how many there are."""
    where = [StockNotRaised.customer_code == customer_code, StockNotRaised.site_id == site_id]
    total = (await db.execute(select(func.count()).select_from(StockNotRaised).where(*where))).scalar_one()
    rows = list((await db.execute(select(StockNotRaised).where(*where)
                                  .order_by(StockNotRaised.nearness.desc(), StockNotRaised.item_number)
                                  .limit(limit))).scalars())
    return rows, int(total)
