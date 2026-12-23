"""Handheld offline: the Scanners page rules as one report builder (chunk 423, owner 23 Dec 2026).

The rules are `scanner_timeline.py`'s: a scanner is cut off during a run of calls the WMS never
answered, inside one app run, so time switched off or logged out never counts. On top of them:

- a gap is site-wide when three or more scanners are cut off at some moment during it; such a
  gap is not the scanner's own fault, so it is reported as an outage and counts toward no
  scanner's figures (owner Q2 a);
- a scanner's check is due when its own local cut-off time in the window reaches 60 minutes,
  or it has 3 or more local gaps, whichever comes first (owner Q1 c);
- a data space with no handheld telemetry has no figure, never a made-up zero (owner Q4 a).

Example: H07 alone cut off 09:12 to 09:40 Tuesday is a 28-minute local gap; H02, H05 and H07 all
cut off 14:05 to 14:15 is one site-wide outage of 10 minutes and adds nothing to H07's 28.
The telemetry carries no company, only a warehouse, so it is read by data space and site.
"""

from __future__ import annotations

import asyncio
from bisect import bisect_left
from dataclasses import dataclass
from datetime import datetime
from typing import Mapping

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config.database import async_session
from app.persistence.models.handheld_telemetry import HandheldEvent
from app.persistence.repositories.site_repository import SiteRepository
from app.services.report_builders import scanner_timeline
from app.services.source_ingestion.handheld_telemetry import reading

#: how many scanners cut off at once make a gap site-wide (the Scanners page's rule)
SITE_WIDE_AT = scanner_timeline.SITE_WIDE_AT
#: a scanner's own cut-off minutes in the window that make its check due (owner Q1 c)
CHECK_MINUTES = 60
#: a scanner's own gaps in the window that make its check due, however short (owner Q1 c)
CHECK_GAPS = 3
#: a runaway guard on the lines one report reads; a busy site sends a few thousand a day
MAX_EVENTS = 200_000


@dataclass(frozen=True, slots=True)
class DeviceOffline:
    """One scanner's own cut-off time in the window, site-wide outages left out."""

    device: str
    site: str | None
    #: the scanner's own cut-off time, unrounded, so the rule never acts on a rounded minute
    local_seconds: float
    local_gaps: int
    longest_seconds: float

    @property
    def local_minutes(self) -> int:
        return round(self.local_seconds / 60)

    @property
    def longest_minutes(self) -> int:
        return round(self.longest_seconds / 60)

    @property
    def needs_check(self) -> bool:
        """Whether the device-health rule says this scanner should be checked: a full 60
        minutes of its own, or 3 own gaps (review of chunk 423: never a rounded minute).

        >>> DeviceOffline("H07", "BRI", 3600, 1, 3600).needs_check, DeviceOffline("H07", "BRI", 120, 3, 60).needs_check
        (True, True)
        >>> DeviceOffline("H07", "BRI", 3570, 2, 2400).needs_check
        False
        """
        return self.local_seconds >= CHECK_MINUTES * 60 or self.local_gaps >= CHECK_GAPS

    def to_record(self) -> dict:
        return {"device": self.device, "site": self.site, "local_minutes": self.local_minutes,
                "local_gaps": self.local_gaps, "longest_minutes": self.longest_minutes,
                "needs_check": self.needs_check}


@dataclass(frozen=True, slots=True)
class SiteWideOutage:
    """A stretch when three or more scanners were cut off together, and which ones."""

    start: datetime
    end: datetime
    devices: tuple[str, ...]
    #: the site, or the warehouse code no one site lists, it happened at
    place: str | None = None

    @property
    def minutes(self) -> int:
        return round((self.end - self.start).total_seconds() / 60)

    def to_record(self) -> dict:
        return {"from": self.start.isoformat(), "to": self.end.isoformat(),
                "minutes": self.minutes, "devices": list(self.devices), "place": self.place}


@dataclass(frozen=True, slots=True)
class HandheldOfflineReport:
    """One window's handheld offline figures for a site, or for every site."""

    site_id: str | None
    start: datetime
    end: datetime
    has_data: bool
    is_complete: bool
    devices: tuple[DeviceOffline, ...]
    outages: tuple[SiteWideOutage, ...]
    #: three or more scanners down together at a warehouse code two sites both list: reported
    #: as a warehouse observation, never as either site's outage (review of chunk 423)
    unplaced_outages: tuple[SiteWideOutage, ...] = ()

    def to_record(self) -> dict:
        """The report as plain JSON data; no telemetry gives no figure, never 0."""
        devices = sorted(self.devices, key=lambda d: (-d.local_minutes, -d.local_gaps, d.device))
        return {
            "site_id": self.site_id,
            "window": {"start": self.start.isoformat(), "end": self.end.isoformat()},
            "has_data": self.has_data, "is_complete": self.is_complete,
            "offline_minutes": (sum(d.local_minutes for d in self.devices)
                                if self.has_data else None),
            "site_wide_outages": len(self.outages) if self.has_data else None,
            "devices_cut_off": sum(1 for d in self.devices if d.local_gaps),
            "needs_check": [d.device for d in devices if d.needs_check],
            "devices": [d.to_record() for d in devices],
            "outages": [o.to_record() for o in self.outages],
            "unplaced_outages": [o.to_record() for o in self.unplaced_outages],
        }


def report_of(timeline: dict, *, site_id: str | None, start: datetime, end: datetime,
              has_data: bool, is_complete: bool,
              site_of: Mapping[str, str] | None = None) -> HandheldOfflineReport:
    """The report from the Scanners page's timeline of the window.

    (H07 alone cut off 28 min) -> H07 28 local minutes, 1 gap, no outage ; (A, B, C at one
    site down together 09:55-10:00 inside longer gaps) -> one outage of 5 min, and each keeps
    its own time outside it
    """
    # Step 1: Every gap grouped where it happened, by the Scanners page's own grouping, because
    # an outage is three scanners at one site down together (scanner_timeline.gaps_by_location)
    groups = scanner_timeline.gaps_by_location(timeline["scanners"], site_of)
    # Step 2: The outages of each place in the shared sweep; a place no one site lists is
    # reported apart, never as a site's outage (review of chunk 423)
    outages: list[SiteWideOutage] = []
    elsewhere: list[SiteWideOutage] = []
    by_place: dict[str, list[SiteWideOutage]] = {}
    for key, gaps in groups.items():
        found = [SiteWideOutage(start=a, end=b, devices=devices,
                                place=scanner_timeline.place_of(key))
                 for a, b, devices in scanner_timeline.sweep(gaps, SITE_WIDE_AT)[0]]
        by_place[key] = found
        (outages if scanner_timeline.is_site(key) else elsewhere).extend(found)
    # Step 3: Each scanner's own time: its gaps joined where they overlap (two app runs at once
    # are one stretch of lost work), less the outages of the places they happened at
    index = {key: (found, [o.end for o in found]) for key, found in by_place.items()}
    devices = tuple(_device_offline(scanner, site_of, index) for scanner in timeline["scanners"])
    return HandheldOfflineReport(site_id=site_id, start=start, end=end, has_data=has_data,
                                 is_complete=is_complete, devices=devices,
                                 outages=tuple(sorted(outages, key=lambda o: o.start)),
                                 unplaced_outages=tuple(sorted(elsewhere, key=lambda o: o.start)))


def _device_offline(scanner: dict, site_of: Mapping[str, str] | None,
                    index: Mapping[str, tuple[list[SiteWideOutage], list[datetime]]]) -> DeviceOffline:
    """One scanner's own figures. Each gap loses only the outages of its own place; what is left
    is joined across the scanner's gaps, so two app runs at once count their lost time once, and
    gaps that overlap make one (review of chunk 423).

    (H07 09:00-09:35 and 09:10-09:45, no outage) -> one gap of 45 min, not 70 ; (H07 at Brighton
    09:00-09:10 and of unknown place 09:09-10:15, Brighton outage 09:20-10:10) -> 75 min
    """
    # Step 1: Each gap's own parts, less the outages of the place it happened at only, read from
    # that place's sorted index so a gap looks only at the outages it touches
    cuts = sorted(((datetime.fromisoformat(cut["from"]), datetime.fromisoformat(cut["to"]),
                    scanner_timeline.site_key(cut.get("warehouse"), site_of))
                   for cut in scanner["cuts"]), key=lambda cut: (cut[0], cut[1]))
    parts: list[tuple[datetime, datetime, int]] = []
    component, reach = -1, None
    for a, b, key in cuts:
        # gaps that overlap are one stretch of lost work
        if reach is None or a > reach:
            component += 1
        reach = b if reach is None or a > reach else max(reach, b)
        found, ends = index.get(key, ([], [])) if key is not None else ([], [])
        parts += [(x, y, component) for x, y in _own_parts(a, b, found, ends)]
    # Step 2: The parts joined in time, so overlapping parts count once, and a stretch counts as
    # one gap whatever it was cut into
    total, longest, by_component = 0.0, 0.0, {}
    for x, y, part_of in _joined(parts):
        total += (y - x).total_seconds()
        by_component[part_of] = by_component.get(part_of, 0.0) + (y - x).total_seconds()
    for seconds in by_component.values():
        longest = max(longest, seconds)
    return DeviceOffline(device=scanner["device"], site=scanner.get("site"),
                         local_seconds=total, local_gaps=len(by_component),
                         longest_seconds=longest)


def _joined(parts: list[tuple[datetime, datetime, int]]) -> list[tuple[datetime, datetime, int]]:
    """Own parts joined where they overlap, each kept under the first stretch it belongs to.
    ((09:00-09:35, 0), (09:10-09:45, 0)) -> [(09:00-09:45, 0)]"""
    joined: list[list] = []
    for x, y, part_of in sorted(parts, key=lambda part: (part[0], part[1])):
        if joined and x <= joined[-1][1]:
            joined[-1][1] = max(joined[-1][1], y)
        else:
            joined.append([x, y, part_of])
    return [tuple(j) for j in joined]


def _own_parts(start: datetime, end: datetime, outages: list[SiteWideOutage],
               ends: list[datetime]) -> list[tuple[datetime, datetime]]:
    """The parts of a gap outside its place's outages; `outages` are in time order and apart,
    and `ends` their ends, so only the outages the gap touches are walked.

    (09:00-10:00, outage 09:55-10:05) -> [09:00-09:55] ; (a one-call gap at 09:57 in that
    outage) -> [] ; (a one-call gap at 09:00, no outage) -> [09:00-09:00]
    """
    parts: list[tuple[datetime, datetime]] = []
    cursor = start
    for at in range(bisect_left(ends, start), len(outages)):
        outage = outages[at]
        if outage.start > end:
            break
        if outage.start <= cursor <= outage.end and start == end:
            return []
        if outage.start > cursor:
            parts.append((cursor, min(outage.start, end)))
        cursor = max(cursor, outage.end)
        if cursor >= end:
            break
    if cursor < end or (start == end and not parts):
        parts.append((cursor, end))
    return [(x, y) for x, y in parts if y > x or start == end]


def is_cut(event: str, failure: str | None, status: int | None) -> bool:
    """Whether a line is a call that got no answer from the WMS at all.

    >>> is_cut("net.call", "unknown_host", 0), is_cut("net.call", "timeout", None)
    (True, True)
    >>> is_cut("net.call", "http_500", 500), is_cut("net.call", None, 200), is_cut("app.crash", "x", None)
    (False, False, False)
    """
    return event == "net.call" and failure is not None and not status


async def read_events(db: AsyncSession, customer_code: str, warehouses: list[str] | None,
                      start: datetime, end: datetime) -> tuple[list[scanner_timeline.Event], bool]:
    """The window's lines of the site's scanners, and whether every one was read.

    (acme, ["AAA"], 72 hours) -> ([Event(DEV1, ...), ...], True) ; (more than MAX_EVENTS) ->
    (the first MAX_EVENTS, False)
    """
    where = [HandheldEvent.customer_code == customer_code, HandheldEvent.device_at >= start,
             HandheldEvent.device_at < end, HandheldEvent.device_name.is_not(None)]
    if warehouses is not None:
        where.append(reading.at_warehouses(warehouses))
    rows = (await db.execute(
        select(HandheldEvent.device_name, HandheldEvent.session_id, HandheldEvent.device_at,
               HandheldEvent.user_name, HandheldEvent.warehouse, HandheldEvent.event,
               HandheldEvent.failure, HandheldEvent.status)
        .where(*where).order_by(HandheldEvent.device_at).limit(MAX_EVENTS + 1))).all()
    events = [scanner_timeline.Event(device=r.device_name, session=r.session_id, at=r.device_at,
                                     user=r.user_name, warehouse=r.warehouse,
                                     is_call=r.event == "net.call",
                                     is_cut=is_cut(r.event, r.failure, r.status),
                                     is_sign_in=r.event == "session.login")
              for r in rows[:MAX_EVENTS]]
    return events, len(rows) <= MAX_EVENTS


async def has_telemetry(db: AsyncSession, customer_code: str,
                        warehouses: list[str] | None) -> bool:
    """Whether the site's scanners (or any, for every site) have ever sent telemetry the session
    may read: an entity read, so a scoped session's own site rule applies to it too.

    (Brighton with scanner lines) -> True ; (London, no telemetry folder) -> False
    """
    query = select(HandheldEvent.id).where(HandheldEvent.customer_code == customer_code)
    if warehouses is not None:
        query = query.where(reading.at_warehouses(warehouses))
    return (await db.scalar(query.limit(1))) is not None


async def read_in(db: AsyncSession, customer_code: str, *, start: datetime, end: datetime,
                  site_id: str | None = None) -> HandheldOfflineReport:
    """The report of [start, end) for one site, or every site, read on the caller's session.

    (acme, BRI, last week) -> Brighton's scanners ; (a data space with no telemetry) -> has_data
    False and no figure ; (not a site of the data space) -> no scanner
    """
    warehouses = await reading.warehouses_of_site(db, customer_code, site_id)
    return await _report(db, customer_code, start=start, end=end, site_id=site_id,
                         warehouses=warehouses)


async def build(customer_code: str, *, start: datetime, end: datetime,
                site_id: str | None = None,
                places: tuple[tuple[str | None, str | None], ...] | None = None,
                session_factory=async_session) -> HandheldOfflineReport:
    """The report for a governed read: the scope's warehouses, in a session from the caller's
    factory (the person's scoped reader). The telemetry has no company, so only warehouses
    narrow it.

    (tmp-live, BRI, ((701, BRI),), 21-28 Dec) -> Brighton's scanners
    """
    async with session_factory() as db:
        # a site's telemetry is every warehouse it stands for, of every company (review of chunk
        # 423), so it is resolved from the site, not from the scope's company pairs; a scope with
        # no site reads every warehouse it may, and one with no pair reads nothing
        if site_id:
            warehouses = await reading.warehouses_of_site(db, customer_code, site_id)
        elif places is None or any(warehouse is None for _company, warehouse in places):
            warehouses = None
        else:
            warehouses = sorted({warehouse for _company, warehouse in places})
        return await _report(db, customer_code, start=start, end=end, site_id=site_id,
                             warehouses=warehouses)


async def _report(db: AsyncSession, customer_code: str, *, start: datetime, end: datetime,
                  site_id: str | None, warehouses: list[str] | None) -> HandheldOfflineReport:
    """The report read on one session."""
    # Step 1: Whether the site's scanners ever sent telemetry, so a site with none says so
    # instead of a zero (owner Q4 a)
    has_data = await has_telemetry(db, customer_code, warehouses)
    events, is_complete = (await read_events(db, customer_code, warehouses, start, end)
                           if has_data else ([], True))
    # Step 2: The timelines and the report off the event loop, because a busy site is
    # thousands of lines
    site_of = await site_by_warehouse(db, customer_code)
    return await asyncio.to_thread(_build_report, events, site_id=site_id, start=start,
                                   end=end, has_data=has_data, is_complete=is_complete,
                                   site_of=site_of)


async def site_by_warehouse(db: AsyncSession, customer_code: str) -> dict[str, str]:
    """The configured site of each warehouse code, every company's pairs alike; a site with no
    pairs is its own warehouse. A code two sites both list is left out, so it counts under its
    own code and never under whichever site sorts first (review of chunk 423).

    (Brighton = 701/BRI, 702/BRX) -> {"BRI": "BRI", "BRX": "BRI"} ; (Brighton and London both
    list WH1) -> WH1 absent
    """
    sites = [site.site_id for site in await SiteRepository(db).list_active(customer_code)]
    pairs = await SiteRepository(db).places_of(customer_code, sites)
    claims: dict[str, set[str]] = {}
    for site in sites:
        for warehouse in {w for _c, w in pairs.get(site, ())} or {site}:
            claims.setdefault(warehouse, set()).add(site)
    return {warehouse: next(iter(owners)) for warehouse, owners in claims.items()
            if len(owners) == 1}


def _build_report(events: list[scanner_timeline.Event], *, site_id: str | None, start: datetime,
                  end: datetime, has_data: bool, is_complete: bool,
                  site_of: Mapping[str, str]) -> HandheldOfflineReport:
    """The timeline and the report in one call, run off the event loop."""
    timeline = scanner_timeline.build(events, start=start, end=end, site_of=site_of)
    return report_of(timeline, site_id=site_id, start=start, end=end, has_data=has_data,
                     is_complete=is_complete, site_of=site_of)
