"""The web Pick releases page's checked figures (chunk 421, owner 23 Dec 2026 Q1 a).

The web page keeps its own feed, charts and filter chips, read from the settled rows. Its fill
rate, units short per unit kind, outcome split, and delivery, customer and item figures come from
here instead: the same reads as the Teams Releases page (`releases_figures`), over every line of
the window, after the fill-rate rule is checked, with each line's unit and customer as at its own
time. A refused rule withholds them all (`withheld`), so the web never shows a figure Teams
refuses.

Example: Brighton's week with bread 10 ordered 8 picked and milk 10 ordered 12 picked gives fill
rate 90%, short 2 EA, one over and one partial, on the web page as in Teams.
"""

from __future__ import annotations

from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_company_session, get_current_customer
from app.services.analytics import settle_reads
from app.services.report_builders import fill_rate as fill_rate_builder
from app.services.teams import releases_figures

router = APIRouter(prefix="/analytics/pick-releases", tags=["analytics"])


@router.get("/figures")
async def pick_release_figures(start: datetime = Query(...), end: datetime = Query(...),
                               site: str | None = Query(default=None),
                               transaction: str | None = Query(default=None),
                               picker: str | None = Query(default=None),
                               item: str | None = Query(default=None),
                               customer_name: str | None = Query(default=None),
                               customer: str = Depends(get_current_customer),
                               db: AsyncSession = Depends(get_company_session)) -> dict:
    """The window's checked figures, with the page's chips applied: {"withheld", "totals",
    "split", "deliveries", "customers", "items_short"}.

    (BRI this week) -> {"withheld": False, "totals": {"fillRate": 0.9, "unitsShort": {"EA": 2},
    ...}, ...} ; (the fill-rate rule edited) -> {"withheld": True, "totals": None, ...}
    """
    # an instant without a zone could be any site's local time, and cannot be compared with one
    # that has a zone: refuse it plainly rather than fail the request (review of chunk 421)
    if start.tzinfo is None or end.tzinfo is None:
        raise HTTPException(400, detail="start and end need a time zone offset")
    if end <= start:
        raise HTTPException(400, detail="the window ends before it starts")
    where = _chips(site, transaction, picker, item)
    try:
        # Step 1: Read everything in one snapshot with the person's scope, so the figures and the
        # item shortages come from the same moment.
        async with fill_rate_builder.snapshot_like(db) as snapshot:
            tables = await releases_figures.window_tables(snapshot, customer, start=start,
                                                          end=end, where=where,
                                                          customer=customer_name)
            items = await releases_figures.short_by_item(snapshot, customer, start=start,
                                                         end=end, where=where)
    except settle_reads.UnknownSettlement as exc:
        raise HTTPException(404, detail=str(exc)) from None
    except settle_reads.ReadProblem as exc:
        raise HTTPException(400, detail=exc.problems) from None
    # Step 2: Withhold every figure when the rule was refused, never one by other rules.
    if tables is None:
        return {"withheld": True, "totals": None, "split": None, "deliveries": [],
                "customers": [], "items_short": {}}
    totals = tables.totals
    return {
        "withheld": False,
        "totals": totals,
        "split": {"exact": totals["exact"], "over": totals["over"],
                  "zeroPick": totals["zeroPicks"], "partial": totals["partials"],
                  "unassessed": totals["unassessed"], "total": totals["lines"]},
        "deliveries": tables.deliveries,
        "customers": tables.customers,
        # a customer filter cannot reach the item read's rows by customer: items then say nothing
        "items_short": {} if customer_name else (items or {}),
    }


def _chips(site: str | None, transaction: str | None, picker: str | None,
           item: str | None) -> list[str]:
    """The chips as settled-row filters. ("BRI", None, "BCHAM", None) -> ["warehouse==BRI",
    "user_name==BCHAM"]"""
    out = [f"warehouse=={site}"] if site else []
    out += [f"transaction_name=={transaction}"] if transaction else []
    out += [f"user_name=={picker}"] if picker else []
    out += [f"item_number=={item}"] if item else []
    return out
