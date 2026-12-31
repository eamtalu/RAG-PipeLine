"""Chunk 426: the Teams Floor page's rows (step 181 on the edge), mirrored when they change.

Five rows per site that has a floor: `site_floor` (what was known before the night) and, for
tonight and last night, the scans and the orders. The rules are in `app/services/floor/`; this
module reads through one company and one site, keeps what it read, and writes what changed.

Chunk 427: a pass builds only what can have changed. The facts and last night's orders depend on
records before tonight began, so they are kept from pass to pass until such a record changes; a
month of scans is named once and then only its new scans. Tonight's orders, the largest row that
changes, are written at most once a minute. Each round says in the log where its time went.

Chunk 430: the nights before last night are kept by a loop of their own (`floor_nights.py`), so
this pass never waits for a night that is over. It only lists them: a sixth row,
`site_floor_deliveries`, names every kept night and the deliveries the page lists in each, for
the page's night list and its search.

Chunk 431: a seventh row, `site_floor_pulse`, says when the floor was last worked out and since
when every source of the warehouse log has answered. It is written with every pass, also one that
found nothing new, so the page can tell a quiet floor from a feed that has stopped.

A site has a floor when the setting TEAMS_FLOOR_SITES names it ("acme:AAA"): the drawing of the
building lives on the edge, and reading the logs of a site nobody can see would be waste.
"""

from __future__ import annotations

import asyncio
import logging
from collections import defaultdict
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from functools import partial
from time import perf_counter
from zoneinfo import ZoneInfo

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.persistence.models.log_ssh_source import WMS_SERVER_LOG_FORMAT, LogSshSource
from app.persistence.repositories.customer_repository import get_customer_timezone
from app.services import scoped_data
from app.services.floor import earlier_nights, pulse, rows
from app.services.floor import reader as floor_reader
from app.services.floor.scans import NameKeeper
from app.services.floor.window import RollingWindow
from app.services.teams import floor_nights
from app.services.teams.floor_scope import key_of, places_of
from app.services.teams.freshness import freshness_for
from app.services.teams.mirror import ChangeTracker, MirrorWriter, write_company_row
from app.services.teams.sites import Site, company_reader, list_sites
from app.services.watchlist import readers
from app.settings import settings

logger = logging.getLogger(__name__)

ROW_TYPE = "site_floor"
NIGHT_ROWS = {"tonight": "site_floor_tonight", "last": "site_floor_last_night"}
ORDER_ROWS = {"tonight": "site_floor_orders", "last": "site_floor_last_orders"}
#: Chunk 430: every kept night with the deliveries the page lists in it.
INDEX_ROW = "site_floor_deliveries"
#: Chunk 431: when the floor was last worked out and the warehouse log last read.
PULSE_ROW = "site_floor_pulse"
#: A place is judged on 30 days before the night, and last night started up to 49 hours ago when
#: the clock goes back.
SCAN_DAYS = 33
#: The WMS shows a balance of a busy place every few days.
ANSWER_DAYS = 8


class Stopwatch:
    """The seconds a round spent in each of its parts, for one line in the log (chunk 427)."""

    def __init__(self) -> None:
        self.seconds: dict[str, float] = defaultdict(float)

    @contextmanager
    def part(self, name: str) -> Iterator[None]:
        """Add the time spent inside the block to a part, also when the block fails.

        (two blocks of "read", 0.2 s and 0.3 s) -> seconds["read"] is 0.5
        """
        began = perf_counter()
        try:
            yield
        finally:
            self.seconds[name] += perf_counter() - began


@dataclass(slots=True)
class KeptRow:
    """A row that is heavy to build, kept from an earlier pass with what it was built for."""

    made_for: tuple
    row: dict


@dataclass(slots=True)
class FloorMemory:
    """What was read of one site, and what was built from it, kept between passes."""

    scans: RollingWindow = field(default_factory=lambda: RollingWindow(
        keep=timedelta(days=SCAN_DAYS), step=timedelta(days=4)))
    answers: RollingWindow = field(default_factory=lambda: RollingWindow(
        keep=timedelta(days=ANSWER_DAYS), step=timedelta(hours=6)))
    #: Chunk 427: each scan's named twin, so a pass names only the scans that are new.
    names: NameKeeper = field(default_factory=NameKeeper)
    #: The heavy rows by row type: the facts and each night's orders.
    kept: dict[str, KeptRow] = field(default_factory=dict)
    #: The earliest moment a record changed since the kept rows were last brought up to date, None
    #: when they all are. It outlives a pass that failed, so the next pass still builds them again.
    stale_from: int | None = None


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


def _memory_of(customer_code: str, site: Site, places: tuple[scoped_data.Place, ...]) -> FloorMemory:
    """What is held of a site as it stands now; what was held of it before a change is let go."""
    key = key_of(customer_code, site, places)
    if key not in _MEMORIES or _MEMORIES[key][0] != places:
        _MEMORIES[key] = (places, FloorMemory())
    return _MEMORIES[key][1]


def _earliest(*moments: int | None) -> int | None:
    """The earliest of some moments, None when none of them is known.

    >>> _earliest(None, 30, 20), _earliest(None, None)
    (20, None)
    """
    known = [moment for moment in moments if moment is not None]
    return min(known) if known else None


def _kept_or_built(held: FloorMemory, name: str, made_for: tuple, *, depends_before: int,
                   build: Callable[[], dict]) -> dict:
    """A heavy row as the pass before left it when nothing it was built from has changed, else
    built now. A row is built from the records before one moment: last night's orders from those
    before last night ended, so a pick of tonight cannot change them.

    (last night's orders, a new pick of tonight) -> the row kept ; (a late line of last night) -> built again ;
    (made for another night, or with another case size) -> built again
    """
    kept = held.kept.get(name)
    is_current = held.stale_from is None or held.stale_from >= depends_before
    if kept is None or kept.made_for != made_for or not is_current:
        held.kept[name] = kept = KeptRow(made_for, build())
    return kept.row


def _nights_index(nights: dict, built: dict[str, dict], kept: dict[str, floor_nights.KeptNight]) -> dict:
    """The list of the kept nights and their deliveries: tonight and last night from the rows just
    built, a night before them from what its own loop keeps, and only once that is there.

    (tonight, last night, two earlier nights of which one is kept so far) -> three nights listed
    """
    listings = {name: earlier_nights.listing_of(built[NIGHT_ROWS[name]]) if name in NIGHT_ROWS else kept[name].listing
                for name, night in nights.items()
                if name in NIGHT_ROWS or (name in kept and kept[name].night == night and kept[name].listing is not None)}
    return earlier_nights.deliveries_index({name: nights[name] for name in listings}, listings)


async def compute(db: AsyncSession, customer_code: str, site: Site, *, now: datetime | None = None,
                  memory: FloorMemory | None = None, watch: Stopwatch | None = None) -> dict[str, dict]:
    """The rows of one site by row type, read inside the session's company: the five of tonight
    and last night, and the list of the kept nights.

    (acme, Site AAA) -> {"site_floor": {...}, "site_floor_tonight": {...}, "site_floor_orders": {...}, ...,
    "site_floor_deliveries": {...}}
    """
    at = now or datetime.now(timezone.utc)
    watch = watch or Stopwatch()
    with watch.part("read"):
        zone_name = await get_customer_timezone(db, customer_code)
        zone = ZoneInfo(zone_name or "UTC")
        # Step 1: Bring what is held up to date; the memory belongs to what the session may read, so
        # that a site that changes its company or warehouse starts again from nothing
        places = places_of(db, site)
        warehouses = sorted({place.warehouse for place in places})
        held = memory or _memory_of(customer_code, site, places)
        scans = await held.scans.up_to(at, partial(floor_reader.read_scans, db, customer_code, warehouses))
        answers = await held.answers.up_to(at, partial(floor_reader.read_answers, db, customer_code, warehouses))
        # Step 2: Add what changed to what an earlier pass may have left unbuilt, otherwise a pass
        # that failed after reading would leave rows that never learn of its lines
        held.stale_from = _earliest(held.stale_from, held.scans.changed_from, held.answers.changed_from)
        fresh = await freshness_for(db, customer_code, threshold=Decimal(1))
        nights = rows.nights_at(at, zone)
        touched = {name: await floor_reader.read_deliveries(db, customer_code, warehouses, night,
                                                            rows.deliveries_in(scans, night))
                   for name, night in nights.items()}

    # Step 3: Build off the event loop, because a month of scans would hold up the consumer; and
    # build only what can have changed (chunk 427), because the facts and last night's orders took
    # half of every pass and change a few times a day at most
    def build() -> dict[str, dict]:
        readings = rows.FloorReadings(held.names.named(scans), answers)
        sizes = rows.case_sizes(answers)
        tonight = nights["tonight"]
        built = {ROW_TYPE: _kept_or_built(held, ROW_TYPE, (tonight.start, nights["last"].start, zone_name),
                                          depends_before=tonight.start,
                                          build=lambda: rows.facts_row(readings, now=at, zone=zone))}
        for name, night in nights.items():
            built[NIGHT_ROWS[name]] = rows.night_row(readings, night, touched[name], data_as_of=fresh.data_as_of)
            built[ORDER_ROWS[name]] = _kept_or_built(held, ORDER_ROWS[name], (night.start, sizes),
                                                     depends_before=night.end,
                                                     build=partial(rows.orders_row, readings, night))
        return built

    with watch.part("build"):
        built = await asyncio.to_thread(build)
        # Step 4: Name only the items the rows mention, otherwise the whole item list would be sent
        items = rows.items_in(built[ROW_TYPE], (built[t] for t in NIGHT_ROWS.values()),
                              (built[t] for t in ORDER_ROWS.values()))
        names = await readers.item_names(db, customer_code, items) if items else {}
        # a new dict, so the kept facts stay as they were built
        facts = {**built[ROW_TYPE], "site_id": site.site_id, "scope": site.name, "timezone": zone_name,
                 "items": {item: rows.tidy(names.get(item), item) for item in sorted(items)}}
        built[ROW_TYPE] = await asyncio.to_thread(rows.fit_facts, facts)
        # Chunk 430: list the nights the page may open. A night before last night is listed from
        # what its own loop keeps, so this pass reads and builds nothing for it
        kept_nights = floor_nights.kept_nights(key_of(customer_code, site, places), places)
        built[INDEX_ROW] = await asyncio.to_thread(
            _nights_index, rows.nights_at(at, zone, settings.teams_floor_earlier_nights), built, kept_nights)
    # Step 5: Every kept row now stands for what is held, so only a later change makes one stale
    held.stale_from = None
    return {row_type: {"as_of": at.isoformat(), **row} for row_type, row in built.items()}


async def write_rows(mirror: MirrorWriter, tracker: ChangeTracker | None, code: str, site: Site, company: str | None,
                     built: dict[str, dict], *, now: float | None = None) -> int:
    """Mirror a site's floor rows under its company's key, and say how many were written. Only
    there: these are the largest rows of all, and no edge ever read them without a company.

    (five rows, tonight's scans changed) -> 1 ; (tonight's orders changed 30 s after their last write) -> 0
    """
    stamp = datetime.now(timezone.utc).timestamp() if now is None else now
    written = 0
    for row_type, row in built.items():
        # Tonight's orders are the largest row that changes, so they wait their turn (chunk 427); so
        # does the list of nights, which changes with every delivery somebody starts (chunk 430)
        gap = settings.teams_floor_orders_seconds if row_type in (ORDER_ROWS["tonight"], INDEX_ROW) else 0.0
        written += await write_company_row(mirror, tracker, row_type, code, site_id=site.site_id, company=company,
                                           payload=row, as_of=row["as_of"], now=stamp, with_plain=False,
                                           min_gap_seconds=gap)
    return written


async def log_sources_of(db: AsyncSession, customer_code: str) -> list[pulse.LogSource]:
    """The sources of a customer's warehouse log that are switched on, with when each last answered.
    One that its breaker switched off after a row of failures still counts: it is the very case in
    which the page must say that the log is no longer read. One switched off by hand does not.

    (two sources on, one off by hand, one of another kind of log) -> the two
    """
    found = await db.execute(
        select(LogSshSource.last_ok_at, LogSshSource.poll_interval_seconds)
        .where(LogSshSource.customer_code == customer_code,
               LogSshSource.log_format == WMS_SERVER_LOG_FORMAT,
               or_(LogSshSource.enabled.is_(True), LogSshSource.auto_disabled_at.is_not(None))))
    return [pulse.LogSource(answered, float(every) if every else settings.ssh_log_fetcher_poll_seconds)
            for answered, every in found]


async def write_pulse(mirror: MirrorWriter, tracker: ChangeTracker | None, code: str, site: Site,
                      company: str | None, sources: list[pulse.LogSource], *, at: datetime | None = None) -> bool:
    """Mirror a site's pulse under its company's key: when its floor was last worked out and since
    when the warehouse log has been read. Whether it was written. It goes out with every pass,
    whether or not anything else changed, but at most every `teams_floor_pulse_seconds`.

    (a pass at 15:46) -> True ; (a pass ten seconds later) -> False ; (one 31 s later, nothing new) -> True
    """
    moment = at or datetime.now(timezone.utc)
    # `built_at` moves with every pass, so the row is new each time and only its gap holds it back
    row = {"as_of": moment.isoformat(), "built_at": moment.isoformat(), **pulse.pulse_row(sources)}
    return await write_company_row(mirror, tracker, PULSE_ROW, code, site_id=site.site_id, company=company,
                                   payload=row, as_of=row["as_of"], now=moment.timestamp(), with_plain=False,
                                   min_gap_seconds=settings.teams_floor_pulse_seconds)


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
    watch, began, rows_written = Stopwatch(), perf_counter(), 0
    async with factory() as db:
        bound = set(only) if only is not None else {
            b.customer_code for b in await TeamsBindingRepository(db).list_all() if b.enabled}
        for code in sorted(bound & floors.keys()):
            sites = [site for site in await list_sites(db, code) if site.site_id in floors[code]]
            # Chunk 431: read once per customer with the plain session, because the sources of a log
            # are no company's figures and a session limited to a company does not see them
            sources = await log_sources_of(db, code) if sites else []
            for site in sites:
                try:
                    async with company_reader(db, code, site=site, session_factory=factory) as reader:
                        built = await compute(reader, code, site, watch=watch)
                        company = scoped_data.company_of(reader)
                    with watch.part("write"):
                        rows_written += await write_rows(mirror, tracker, code, site, company, built)
                        # the pulse is not counted: a round that found nothing new still writes it,
                        # and such a round stays out of the journal
                        await write_pulse(mirror, tracker, code, site, company, sources)
                    written.append(f"{code}:{site.site_id}")
                except Exception:
                    logger.exception("teams.floor_page_failed customer=%s site=%s", code, site.site_id)
                    await db.rollback()
    # Chunk 427: where the round's time went, once per round that wrote something; a round that
    # found nothing new stays out of the journal
    if rows_written:
        spent = watch.seconds
        logger.info("teams.floor_round sites=%s rows=%s read_s=%.1f build_s=%.1f write_s=%.1f all_s=%.1f",
                    len(written), rows_written, spent["read"], spent["build"], spent["write"], perf_counter() - began)
    return written
