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
    company: str | None
    item: str
    location: str | None
    reason: str
    nearness: float
    figures: dict = field(default_factory=dict)


#: Replace every company's rows: a run read with no company of its own (a test without a reader).
EVERY_COMPANY = object()


async def replace(db: AsyncSession, customer_code: str, hidden: Iterable[Hidden], *, now: datetime,
                  keep_kinds: Collection[str] = frozenset(), company=EVERY_COMPANY) -> int:
    """Replace one company's list of every kind not in `keep_kinds`; how many rows were written. The
    caller commits.

    (count read whole, release read cut) -> the count gaps replaced, the release items kept as they were ;
    (company 701) -> 701's rows replaced, 915's kept (Codex review of step 158)
    """
    rows = [h for h in hidden if h.kind not in keep_kinds]
    kinds = {h.kind for h in rows} | ({"count_gap", "chronic_short"} - set(keep_kinds))
    # Step 1: Drop the kinds this run read whole, even when none is hidden now, so a list empties;
    # only the run's own company, because another company's list was not read by this run
    where = [StockNotRaised.customer_code == customer_code, StockNotRaised.kind.in_(sorted(kinds))]
    if company is not EVERY_COMPANY:
        where.append(StockNotRaised.company.is_(None) if company is None else StockNotRaised.company == company)
    await db.execute(delete(StockNotRaised).where(*where))
    db.add_all([StockNotRaised(customer_code=customer_code, company=h.company, site_id=h.site_id, kind=h.kind,
                               item_number=h.item,
                               location=h.location, figures=h.figures, reason=h.reason[:240],
                               nearness=h.nearness, judged_at=now) for h in rows])
    await db.flush()
    return len(rows)


async def by_site(db: AsyncSession, customer_code: str, company: str | None, *, limit: int,
                  site_id: str | None = None) -> dict[str | None, tuple[list[StockNotRaised], int]]:
    """Each site's hidden gaps and items of one company, nearest to the line first, at most `limit`
    a site, and how many there are; one read for every site.

    (BRI with 89 count gaps and 24 short items, limit 200) -> {"BRI": (113 rows, 113)}
    """
    t = StockNotRaised
    # Step 1: Only the company the row is built for, because another company's gap at the same site
    # code is not this company's stock (Codex review of PR #204)
    where = [t.customer_code == customer_code,
             t.company.is_(None) if company is None else t.company == company,
             *([t.site_id == site_id] if site_id is not None else [])]
    rank = func.row_number().over(partition_by=t.site_id, order_by=(t.nearness.desc(), t.item_number)).label("rank")
    total = func.count().over(partition_by=t.site_id).label("total")
    ranked = select(t.id, rank, total).where(*where).subquery()
    # Step 2: Rank inside the database, so a site with thousands of hidden gaps sends only its nearest
    rows = (await db.execute(select(t, ranked.c.total).join(ranked, ranked.c.id == t.id)
                             .where(ranked.c.rank <= limit).order_by(t.site_id, ranked.c.rank))).all()
    out: dict[str | None, tuple[list[StockNotRaised], int]] = {}
    for row, count in rows:
        listed, _ = out.get(row.site_id, ([], 0))
        out[row.site_id] = ([*listed, row], int(count))
    return out
