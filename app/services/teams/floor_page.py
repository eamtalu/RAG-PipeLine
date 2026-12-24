"""Chunk 426: the Teams Floor page's rows (step 181 on the edge), mirrored each minute.

Five rows per site that has a floor: `site_floor` (what was known before the night) and, for
tonight and last night, the scans and the orders. The rules are in `app/services/floor/`; this
module reads through one company and one site, keeps what it read, and writes what changed.

A site has a floor when the setting TEAMS_FLOOR_SITES names it ("acme:AAA"): the drawing of the
building lives on the edge, and reading the logs of a site nobody can see would be waste.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from functools import partial
from zoneinfo import ZoneInfo

from sqlalchemy.ext.asyncio import AsyncSession

from app.persistence.repositories.customer_repository import get_customer_timezone
from app.services import scoped_data
from app.services.floor import reader as floor_reader
from app.services.floor import rows
from app.services.floor.scans import with_names
from app.services.floor.window import RollingWindow
from app.services.teams.freshness import freshness_for
from app.services.teams.mirror import ChangeTracker, MirrorWriter, write_company_row
from app.services.teams.sites import Site, company_reader, list_sites
from app.services.watchlist import readers

logger = logging.getLogger(__name__)

ROW_TYPE = "site_floor"
NIGHT_ROWS = {"tonight": "site_floor_tonight", "last": "site_floor_last_night"}
ORDER_ROWS = {"tonight": "site_floor_orders", "last": "site_floor_last_orders"}
#: A place is judged on 30 days before the night, and last night started up to 49 hours ago when
#: the clock goes back.
SCAN_DAYS = 33
#: The WMS shows a balance of a busy place every few days.
ANSWER_DAYS = 8


@dataclass(slots=True)
class FloorMemory:
    """What was read of one site, kept between passes."""

    scans: RollingWindow = field(default_factory=lambda: RollingWindow(
        keep=timedelta(days=SCAN_DAYS), step=timedelta(days=4)))
    answers: RollingWindow = field(default_factory=lambda: RollingWindow(
        keep=timedelta(days=ANSWER_DAYS), step=timedelta(hours=6)))


#: One memory per data space, company and site, with the warehouses it was read for: no company's
#: lines can reach another's page, nor those of a warehouse the site no longer stands for.
_MEMORIES: dict[tuple[str, str | None, str], tuple[tuple[scoped_data.Place, ...], FloorMemory]] = {}


def floor_sites_of(setting: str) -> dict[str, set[str]]:
    """The sites with a floor, by data space.

    >>> floor_sites_of("acme:AAA, acme:BBB,beta:AAA") == {"acme": {"AAA", "BBB"}, "beta": {"AAA"}}
    True
    >>> floor_sites_of("")
    {}
    """
    found: dict[str, set[str]] = {}
    for part in setting.split(","):
        code, _, site = part.strip().partition(":")
        if code and site:
            found.setdefault(code, set()).add(site)
    return found


def _places_of(db: AsyncSession, site: Site) -> tuple[scoped_data.Place, ...]:
    """The company and warehouse pairs the session may read, or the site as its own warehouse."""
    scope = scoped_data.scope_in(db)
    return scope.site_places if scope else (scoped_data.Place(None, site.site_id),)


def _memory_of(customer_code: str, site: Site, places: tuple[scoped_data.Place, ...]) -> FloorMemory:
    """What is held of a site as it stands now; what was held of it before a change is let go."""
    key = (customer_code, places[0].company if places else None, site.site_id)
    if key not in _MEMORIES or _MEMORIES[key][0] != places:
        _MEMORIES[key] = (places, FloorMemory())
    return _MEMORIES[key][1]


async def compute(db: AsyncSession, customer_code: str, site: Site, *, now: datetime | None = None,
                  memory: FloorMemory | None = None) -> dict[str, dict]:
    """The five rows of one site by row type, read inside the session's company.

    (acme, Site AAA) -> {"site_floor": {...}, "site_floor_tonight": {...}, "site_floor_orders": {...}, ...}
    """
    at = now or datetime.now(timezone.utc)
    zone_name = await get_customer_timezone(db, customer_code)
    zone = ZoneInfo(zone_name or "UTC")
    # Step 1: Bring what is held up to date; the memory belongs to what the session may read, so that
    # a site that changes its company or warehouse starts again from nothing
    places = _places_of(db, site)
    warehouses = sorted({place.warehouse for place in places})
    held = memory or _memory_of(customer_code, site, places)
    scans = await held.scans.up_to(at, partial(floor_reader.read_scans, db, customer_code, warehouses))
    answers = await held.answers.up_to(at, partial(floor_reader.read_answers, db, customer_code, warehouses))
    fresh = await freshness_for(db, customer_code, threshold=Decimal(1))
    nights = rows.nights_at(at, zone)
    touched = {name: await floor_reader.read_deliveries(db, customer_code, warehouses, night, rows.deliveries_in(scans, night))
               for name, night in nights.items()}

    # Step 2: Build off the event loop, because a month of scans would hold up the consumer
    def build() -> dict[str, dict]:
        readings = rows.FloorReadings(with_names(scans), answers)
        built = {ROW_TYPE: rows.facts_row(readings, now=at, zone=zone)}
        for name, night in nights.items():
            built[NIGHT_ROWS[name]] = rows.night_row(readings, night, touched[name], data_as_of=fresh.data_as_of)
            built[ORDER_ROWS[name]] = rows.orders_row(readings, night)
        return built

    built = await asyncio.to_thread(build)
    # Step 3: Name only the items the rows mention, otherwise the whole item list would be sent
    items = rows.items_in(built[ROW_TYPE], (built[t] for t in NIGHT_ROWS.values()), (built[t] for t in ORDER_ROWS.values()))
    names = await readers.item_names(db, customer_code, items) if items else {}
    built[ROW_TYPE] |= {"site_id": site.site_id, "scope": site.name, "timezone": zone_name,
                        "items": {item: rows.tidy(names.get(item), item) for item in sorted(items)}}
    built[ROW_TYPE] = await asyncio.to_thread(rows.fit_facts, built[ROW_TYPE])
    return {row_type: {"as_of": at.isoformat(), **row} for row_type, row in built.items()}


async def write_rows(mirror: MirrorWriter, tracker: ChangeTracker | None, code: str, site: Site, company: str | None,
                     built: dict[str, dict]) -> None:
    """Mirror a site's floor rows under its company's key. Only there: these are the largest rows
    of all, and no edge ever read them without a company."""
    stamp = datetime.now(timezone.utc).timestamp()
    for row_type, row in built.items():
        await write_company_row(mirror, tracker, row_type, code, site_id=site.site_id, company=company, payload=row,
                                as_of=row["as_of"], now=stamp, with_plain=False)


async def sweep_once(mirror: MirrorWriter, *, floors: dict[str, set[str]], only: list[str] | None = None,
                     tracker: ChangeTracker | None = None, session_factory=None) -> list[str]:
    """Mirror the floor rows of every site that has a floor, for the bound and enabled customers
    or `only`; the "customer:site" written. One failure skips that site.

    (acme bound, floors {"acme": {"AAA"}}) -> ["acme:AAA"] ; (a site the customer does not have) -> []
    """
    from app.config.database import async_session
    from app.persistence.repositories.teams_repository import TeamsBindingRepository

    factory = session_factory or async_session
    written: list[str] = []
    async with factory() as db:
        bound = set(only) if only is not None else {
            b.customer_code for b in await TeamsBindingRepository(db).list_all() if b.enabled}
        for code in sorted(bound & floors.keys()):
            for site in await list_sites(db, code):
                if site.site_id not in floors[code]:
                    continue
                try:
                    async with company_reader(db, code, site=site, session_factory=factory) as reader:
                        built = await compute(reader, code, site)
                        company = scoped_data.company_of(reader)
                    await write_rows(mirror, tracker, code, site, company, built)
                    written.append(f"{code}:{site.site_id}")
                except Exception:
                    logger.exception("teams.floor_page_failed customer=%s site=%s", code, site.site_id)
                    await db.rollback()
    return written
