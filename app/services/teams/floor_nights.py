"""Chunk 430: the nights before last night of the Floor page (edge step 190), kept by a loop of their own.

A delivery number typed on the Floor opens its delivery for as many nights back as
TEAMS_FLOOR_EARLIER_NIGHTS says. Tonight's rows are written again every few seconds and must never
wait for a night that is over, so those nights are read, built and written here, apart from
`floor_page.py`:

- a night is built right after the noon at which it stops being last night, from the scans and WMS
  answers that last night's rows are built from at that noon, so its figures stay what they were;
- every six hours all of them are built again from a fresh read, for lines that arrive days late,
  and only a row that changed is written;
- what is kept is there for the fast loop to list (`kept_nights`), with the deliveries of each.

The rules are in `app/services/floor/earlier_nights.py`. Run by `app/teams_consumer.py`.
"""

from __future__ import annotations

import asyncio
import logging
from bisect import bisect_left
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from functools import partial
from time import perf_counter
from zoneinfo import ZoneInfo

from sqlalchemy.ext.asyncio import AsyncSession

from app.persistence.repositories.customer_repository import get_customer_timezone
from app.services import scoped_data
from app.services.floor import earlier_nights, rows
from app.services.floor import reader as floor_reader
from app.services.floor.night import DAY, Night
from app.services.floor.scans import Scan, with_names
from app.services.teams.floor_scope import FloorKey, key_of, places_of
from app.services.teams.freshness import freshness_for
from app.services.teams.mirror import ChangeTracker, MirrorWriter, write_company_row
from app.services.teams.sites import Site, company_reader, list_sites
from app.services.watchlist import readers
from app.settings import settings

logger = logging.getLogger(__name__)

NIGHT_ROW = "site_floor_night"
ORDERS_ROW = "site_floor_night_orders"
#: What a night is built from, counted back from its start: what last night's rows are built from
#: at noon (33 days of scans and 8 days of answers back from the night's end).
SCAN_DAYS = 32
ANSWER_DAYS = 7
#: One read covers at most this much, because the log tables are slow over long periods.
SCAN_STEP = timedelta(days=4)
ANSWER_STEP = timedelta(hours=6)
#: A log loaded by hand arrives days late, so now and then every kept night is built again.
REBUILD_EVERY = timedelta(hours=6)
#: A finished night's rows live two days on the edge. They are offered to the store with every
#: build, so every six hours, and a tracker of this age writes an unchanged one again once a day.
REWRITE_SECONDS = 86_400.0


@dataclass(frozen=True, slots=True)
class KeptNight:
    """One night before last night as it was last built."""

    night: Night
    #: Whether the data went as far as the night's end when it was built.
    is_whole: bool
    built_at: datetime
    scans: dict
    orders: dict
    #: What the list of nights says of it; None until its rows are finished.
    listing: earlier_nights.Listing | None = None


@dataclass(slots=True)
class NightsMemory:
    """What is kept of one site's earlier nights between two looks."""

    kept: dict[str, KeptNight] = field(default_factory=dict)
    #: When every kept night was last built from a fresh read.
    all_built_at: datetime | None = None


#: One memory per data space, company and site, with the warehouses it was read for, as the fast
#: loop keeps its own: nothing stays of a warehouse the site no longer stands for.
_MEMORIES: dict[FloorKey, tuple[tuple[scoped_data.Place, ...], NightsMemory]] = {}


def _memory_of(key: FloorKey, places: tuple[scoped_data.Place, ...]) -> NightsMemory:
    """What is kept of a site as it stands now; what was kept of it before a change is let go."""
    if key not in _MEMORIES or _MEMORIES[key][0] != places:
        _MEMORIES[key] = (places, NightsMemory())
    return _MEMORIES[key][1]


def kept_nights(key: FloorKey, places: tuple[scoped_data.Place, ...]) -> dict[str, KeptNight]:
    """The nights before last night that are kept of one site as it stands now, by the day each
    starts on.

    (nothing built yet, or the site moved to another warehouse) -> {} ;
    (after the first look) -> {"2026-12-28": KeptNight(...), ...}
    """
    held = _MEMORIES.get(key)
    return dict(held[1].kept) if held is not None and held[0] == places else {}


def _is_whole(night: Night, data_as_of: datetime | None) -> bool:
    """Whether the data goes as far as the end of a night.

    >>> noon = datetime(1970, 1, 2, 12, tzinfo=timezone.utc)
    >>> _is_whole(Night(43200, 129600), noon), _is_whole(Night(43200, 129600), noon.replace(hour=11))
    (True, False)
    >>> _is_whole(Night(0, 1), None)
    False
    """
    return data_as_of is not None and data_as_of.timestamp() >= night.end


def nights_to_build(memory: NightsMemory, earlier: dict[str, Night], now: datetime,
                    data_as_of: datetime | None) -> list[str]:
    """The nights that have to be built in this look, newest first: all of them at the start and
    every six hours, else the one that is new since noon, and one built before its data was whole.

    (nothing kept) -> every night ; (a minute later) -> [] ; (the first look after noon) -> the newest ;
    (six hours after the last full build) -> every night
    """
    if memory.all_built_at is None or now - memory.all_built_at >= REBUILD_EVERY:
        return list(earlier)
    wanted = []
    for name, night in earlier.items():
        kept = memory.kept.get(name)
        if kept is None or kept.night != night or (not kept.is_whole and _is_whole(night, data_as_of)):
            wanted.append(name)
    return wanted


async def _read_in_steps(read: Callable[[datetime, datetime], Awaitable[list]], since: int, until: int,
                         step: timedelta) -> list:
    """Everything of a period in time order, read a step at a time.

    (ten days in steps of four) -> three reads, joined
    """
    found: list = []
    at, end = datetime.fromtimestamp(since, timezone.utc), datetime.fromtimestamp(until, timezone.utc)
    while at < end:
        upto = min(at + step, end)
        found += await read(at, upto)
        at = upto
    return sorted(found, key=lambda one: one.at)


def _between(records: list, since: int, until: int) -> list:
    """The records of a period; they are held in time order.

    >>> [scan.at for scan in _between([Scan(5, "pick"), Scan(9, "pick"), Scan(12, "pick")], 9, 12)]
    [9]
    """
    at = lambda one: one.at  # noqa: E731
    return records[bisect_left(records, since, key=at):bisect_left(records, until, key=at)]


@dataclass(frozen=True, slots=True)
class _Read:
    """What was read for the nights to build, in time order, and how far the data goes."""

    scans: list[Scan]
    answers: list
    deliveries: dict[str, list]
    data_as_of: datetime | None


def _built(wanted: dict[str, Night], read: _Read, zone, now: datetime) -> dict[str, KeptNight]:
    """Each wanted night built from the days before its start up to its end, still without the
    names of its items.

    (two nights wanted) -> {"2026-12-28": KeptNight(...), "2026-12-27": KeptNight(...)}
    """
    built = {}
    for name, night in wanted.items():
        # Step 1: Give the night what last night's rows are built from at noon and nothing later,
        # otherwise it would change its figures on the day it gets rows of its own, and again
        # with every build after that
        readings = rows.FloorReadings(with_names(_between(read.scans, night.start - SCAN_DAYS * DAY, night.end)),
                                      _between(read.answers, night.start - ANSWER_DAYS * DAY, night.end))
        built[name] = KeptNight(
            night, _is_whole(night, read.data_as_of), now,
            earlier_nights.night_row(readings, night, read.deliveries[name], zone=zone, data_as_of=read.data_as_of),
            rows.orders_row(readings, night))
    return built


def _named(built: dict[str, KeptNight], names: dict[str, str]) -> dict[str, KeptNight]:
    """The built nights with the names of the items each row mentions, each fitted to one row, and
    with what the list of nights says of each, worked out once here and not in every fast pass."""
    finished = {}
    for name, one in built.items():
        scans = earlier_nights.finished_night(one.scans, names)
        finished[name] = KeptNight(one.night, one.is_whole, one.built_at, scans,
                                   earlier_nights.finished_orders(one.orders, names), earlier_nights.listing_of(scans))
    return finished


async def keep(db: AsyncSession, customer_code: str, site: Site, *, now: datetime | None = None,
               memory: NightsMemory | None = None) -> dict[str, KeptNight]:
    """Bring what is kept of one site's earlier nights up to date, inside the session's company;
    the nights that were built in this look, by the day each starts on.

    (the first look, three earlier nights) -> all three ; (the next look) -> {} ;
    (the first look after noon) -> the night that was last night until then
    """
    at = now or datetime.now(timezone.utc)
    zone_name = await get_customer_timezone(db, customer_code)
    zone = ZoneInfo(zone_name or "UTC")
    places = places_of(db, site)
    held = memory or _memory_of(key_of(customer_code, site, places), places)
    fresh = await freshness_for(db, customer_code, threshold=Decimal(1))
    nights = rows.nights_at(at, zone, settings.teams_floor_earlier_nights)
    earlier = {name: night for name, night in nights.items() if name not in ("tonight", "last")}
    names_wanted = nights_to_build(held, earlier, at, fresh.data_as_of)
    # Step 1: Let go of the night that fell off the list at noon, otherwise its rows would stay
    # in memory, and listed, for as long as the consumer runs
    for name in [name for name in held.kept if name not in earlier]:
        del held.kept[name]
    if not names_wanted:
        return {}
    # Step 2: Read once what all the wanted nights need together, because the same days serve
    # several nights and each read of the log tables is slow
    wanted = {name: earlier[name] for name in names_wanted}
    warehouses = sorted({place.warehouse for place in places})
    first, last = min(night.start for night in wanted.values()), max(night.end for night in wanted.values())
    scans = await _read_in_steps(partial(floor_reader.read_scans, db, customer_code, warehouses),
                                 first - SCAN_DAYS * DAY, last, SCAN_STEP)
    answers = await _read_in_steps(partial(floor_reader.read_answers, db, customer_code, warehouses),
                                   first - ANSWER_DAYS * DAY, last, ANSWER_STEP)
    deliveries = {name: await floor_reader.read_deliveries(db, customer_code, warehouses, night,
                                                           rows.deliveries_in(_between(scans, night.start, night.end), night))
                  for name, night in wanted.items()}
    # Step 3: Build off the event loop, because a month of scans for ten nights would hold up the
    # consumer for seconds
    built = await asyncio.to_thread(_built, wanted, _Read(scans, answers, deliveries, fresh.data_as_of), zone, at)
    items = set().union(*(earlier_nights.items_of_night(one.scans) | earlier_nights.items_of_orders(one.orders)
                          for one in built.values()))
    names = await readers.item_names(db, customer_code, items) if items else {}
    finished = await asyncio.to_thread(_named, built, names)
    held.kept |= finished
    if len(wanted) == len(earlier):
        held.all_built_at = at
    return finished


async def write_rows(mirror: MirrorWriter, tracker: ChangeTracker | None, code: str, site: Site, company: str | None,
                     built: dict[str, KeptNight], *, now: float | None = None) -> int:
    """Offer the rows of the nights just built to the store under the company's key, and say how
    many were written. A night that was built again and came out the same is not written, unless
    its rows were last written a day ago: the tracker knows what the store holds.

    (three nights built for the first time) -> 6 ; (all built again after six hours, one changed) -> 2 ;
    (built again a day after they were written, none changed) -> 6
    """
    stamp = datetime.now(timezone.utc).timestamp() if now is None else now
    written = 0
    for name, kept in built.items():
        as_of = kept.built_at.isoformat()
        for row_type, row in ((NIGHT_ROW, kept.scans), (ORDERS_ROW, kept.orders)):
            written += await write_company_row(mirror, tracker, row_type, code, site_id=site.site_id, company=company,
                                               payload={"as_of": as_of, **row}, as_of=as_of, now=stamp,
                                               with_plain=False, night_id=name)
    return written


async def sweep_once(mirror: MirrorWriter, *, floors: dict[str, set[str]], only: list[str] | None = None,
                     tracker: ChangeTracker | None = None, session_factory=None) -> list[str]:
    """Keep the earlier nights of every site that has a floor, for the bound and enabled customers
    or `only`; the "customer:site" looked at. One failure skips that site.

    (acme bound, floors {"acme": {"AAA"}}) -> ["acme:AAA"] ; (one night kept only) -> []
    """
    from app.config.database import async_session
    from app.persistence.repositories.teams_repository import TeamsBindingRepository

    if settings.teams_floor_earlier_nights <= 1:
        return []
    factory = session_factory or async_session
    looked: list[str] = []
    async with factory() as db:
        bound = set(only) if only is not None else {
            b.customer_code for b in await TeamsBindingRepository(db).list_all() if b.enabled}
        for code in sorted(bound & floors.keys()):
            for site in await list_sites(db, code):
                if site.site_id not in floors[code]:
                    continue
                try:
                    began = perf_counter()
                    async with company_reader(db, code, site=site, session_factory=factory) as reader:
                        built = await keep(reader, code, site)
                        company = scoped_data.company_of(reader)
                    rows_written = await write_rows(mirror, tracker, code, site, company, built)
                    looked.append(f"{code}:{site.site_id}")
                    if built:
                        logger.info("teams.floor_nights customer=%s site=%s built=%s rows=%s all_s=%.1f", code,
                                    site.site_id, len(built), rows_written, perf_counter() - began)
                except Exception:
                    logger.exception("teams.floor_nights_failed customer=%s site=%s", code, site.site_id)
                    await db.rollback()
    return looked
