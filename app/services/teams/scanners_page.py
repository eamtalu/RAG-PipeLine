"""Chunk 371: the Teams Scanners page's row (handheld health), mirrored every five minutes.

One row per site and for the whole customer, `site_scanners`: the last 72 hours of the handheld
telemetry, as one timeline per scanner (on, signed in, cut off from the WMS) and a summary that
says whether any cut-off was site-wide. The rules are in `scanner_timeline.py`.

The telemetry log carries no company, only a warehouse, so the row is read by data space and site,
never through the company scope (as the web app's handheld feed, chunk 369). It is still written
under the enabled company's key, as every page row is, and says so in `company_note`. A data space
with no handheld telemetry at all gets a row that says so (`has_data` false), so the page can tell
"nothing collected" apart from "nothing used in the last 72 hours".
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import exists, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.persistence.models.handheld_telemetry import HandheldEvent
from app.persistence.repositories.customer_repository import get_customer_timezone
from app.services import scoped_data
from app.services.source_ingestion.handheld_telemetry import reading
from app.services.report_builders import handheld_offline, scanner_timeline
from app.services.teams import stock_page
from app.services.teams.mirror import ChangeTracker, MirrorWriter, write_company_row
from app.services.teams.sites import ALL_SITES_ID, Site, company_reader, list_sites

logger = logging.getLogger(__name__)

ROW_TYPE = "site_scanners"
#: The page's rolling window (owner, 20 Dec 2026).
WINDOW_HOURS = 72
MAX_ROW_BYTES = stock_page.MAX_ROW_BYTES
_size = stock_page._size
COMPANY_NOTE = "Handheld logs carry no company, so this is every company at the site."


async def compute(db: AsyncSession, customer_code: str, site: Site | None, *, now: datetime | None = None) -> dict:
    """The Scanners page row for one site, or for the whole data space when `site` is None.

    (acme, Site AAA) -> {"site_id": "AAA", "has_data": True, "summary": {...}, "scanners": [...]} ;
    (a data space with no telemetry) -> the same keys with has_data False and no scanners
    """
    # Step 1: The window and the site's warehouses, because an event names a warehouse and a site
    # may stand for more than one; a site the data space does not have reads nothing
    end = now or datetime.now(timezone.utc)
    start = end - timedelta(hours=WINDOW_HOURS)
    warehouses = await reading.warehouses_of_site(db, customer_code, site.site_id if site else None)
    # Step 2: Whether the data space has any telemetry and when it was last heard from, so the page
    # can say "nothing collected" rather than "nothing used"
    has_data = bool(await db.scalar(select(exists().where(HandheldEvent.customer_code == customer_code))))
    last_at = await db.scalar(select(func.max(HandheldEvent.device_at))
                              .where(HandheldEvent.customer_code == customer_code)) if has_data else None
    events, is_complete = await handheld_offline.read_events(db, customer_code, warehouses, start, end) if has_data else ([], True)
    # Step 3: The timelines off the event loop, because a busy site is thousands of lines
    # the same site grouping as the handheld offline builder, so the page and the figures agree
    # on what a site-wide outage is (review of chunk 423)
    site_of = await handheld_offline.site_by_warehouse(db, customer_code)
    built = await asyncio.to_thread(scanner_timeline.build, events, start=start, end=end,
                                    site_of=site_of)
    row = {
        "available": True, "as_of": end.isoformat(), "site_id": site.site_id if site else ALL_SITES_ID,
        "scope": site.name if site else "all sites", "timezone": await get_customer_timezone(db, customer_code),
        "company_note": COMPANY_NOTE, "has_data": has_data,
        "last_activity_at": last_at.isoformat() if last_at else None,
        "incomplete": not is_complete, **built,
    }
    # Step 4: Keep the row inside the edge's item size: the tail of the list gives way, the
    # summary stays whole and the row says what was cut
    while len(row["scanners"]) > 1 and _size(row) > MAX_ROW_BYTES:
        row["scanners"] = row["scanners"][: len(row["scanners"]) // 2]
        row["trimmed"] = [f"scanners cut to {len(row['scanners'])}"]
    return row


async def _write(mirror: MirrorWriter, tracker: ChangeTracker | None, code: str, company: str | None, row: dict) -> None:
    await write_company_row(mirror, tracker, ROW_TYPE, code, site_id=row["site_id"], company=company, payload=row,
                            as_of=row["as_of"], now=datetime.now(timezone.utc).timestamp())


async def sweep_once(mirror: MirrorWriter, *, only: list[str] | None = None, tracker: ChangeTracker | None = None,
                     max_sites: int = 3, session_factory=None) -> list[str]:
    """Mirror the Scanners row (the whole customer and each active site) for every bound, enabled
    customer, or `only`; the codes written. One failure skips that customer.

    (acme with sites AAA, BBB) -> SITE#all|AAA|BBB#SCANNERS under the enabled company ; (mirror down) -> []
    """
    from app.config.database import async_session
    from app.persistence.repositories.teams_repository import TeamsBindingRepository

    factory = session_factory or async_session
    written: list[str] = []
    async with factory() as db:
        codes = list(only) if only is not None else sorted(
            {b.customer_code for b in await TeamsBindingRepository(db).list_all() if b.enabled})
        for code in codes:
            try:
                # Step 1: The company the rows are keyed under, the one every other page row of
                # this customer is written under
                async with company_reader(db, code, session_factory=factory) as reader:
                    company = scoped_data.company_of(reader)
                # Step 2: The whole customer first, then each site
                for site in [None, *(await list_sites(db, code))[:max_sites]]:
                    await _write(mirror, tracker, code, company, await compute(db, code, site))
                written.append(code)
            except Exception:
                logger.exception("teams.scanners_page_failed customer=%s", code)
                await db.rollback()
    return written
