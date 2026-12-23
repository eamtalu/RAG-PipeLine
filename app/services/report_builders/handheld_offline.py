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

    @property
    def minutes(self) -> int:
        return round((self.end - self.start).total_seconds() / 60)

    def to_record(self) -> dict:
        return {"from": self.start.isoformat(), "to": self.end.isoformat(),
                "minutes": self.minutes, "devices": list(self.devices)}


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
        }


def report_of(timeline: dict, *, site_id: str | None, start: datetime, end: datetime,
              has_data: bool, is_complete: bool,
              site_of: Mapping[str, str] | None = None) -> HandheldOfflineReport:
    """The report from the Scanners page's timeline of the window.

    (H07 alone cut off 28 min) -> H07 28 local minutes, 1 gap, no outage ; (A, B, C at one
    site down together 09:55-10:00 inside longer gaps) -> one outage of 5 min, and each keeps
    its own time outside it
    """
    # Step 1: Every gap with its scanner and site, because an outage is three scanners of one
    # site down together; scanners at three sites are three local problems
    by_site: dict[str | None, list[tuple[str, datetime, datetime]]] = {}
    for scanner in timeline["scanners"]:
        for cut in scanner["cuts"]:
            # the configured site of the warehouse the scanner was at when it lost the WMS, so
            # Brighton's BRI and BRX scanners make one site (review of chunk 423)
            warehouse = cut.get("warehouse") or scanner.get("site")
            by_site.setdefault(scanner_timeline.site_key(warehouse, site_of), []).append(
                (scanner["device"], datetime.fromisoformat(cut["from"]),
                 datetime.fromisoformat(cut["to"])))
    # Step 2: The outages of each site in one sweep over the gaps' ends, so a busy week stays
    # linear, and each gap keeps only its time outside them as the scanner's own
    outages: list[SiteWideOutage] = []
    own: dict[str, list[float]] = {}
    for gaps in by_site.values():
        found = _site_outages(gaps)
        outages += found
        ends = [outage.end for outage in found]
        for device, a, b in gaps:
            seconds = _outside(a, b, found, ends)
            if seconds is not None:
                own.setdefault(device, []).append(seconds)
    # Step 3: Each scanner's own figures, so its check rests on what only it went through
    devices = tuple(
        DeviceOffline(device=scanner["device"], site=scanner.get("site"),
                      local_seconds=sum(own.get(scanner["device"], ())),
                      local_gaps=len(own.get(scanner["device"], ())),
                      longest_seconds=max(own.get(scanner["device"], ()), default=0.0))
        for scanner in timeline["scanners"])
    return HandheldOfflineReport(site_id=site_id, start=start, end=end, has_data=has_data,
                                 is_complete=is_complete, devices=devices,
                                 outages=tuple(sorted(outages, key=lambda o: o.start)))


def _site_outages(gaps: list[tuple[str, datetime, datetime]]) -> list[SiteWideOutage]:
    """The stretches when SITE_WIDE_AT or more of one site's scanners were down together. A gap
    that ends when another starts overlaps it, so a start is counted before an end at one moment.

    (A 09:00-10:00, B 09:50-10:10, C 09:55-10:05) -> [09:55-10:00, A B C]
    """
    marks = sorted([(a, 0, device) for device, a, _b in gaps]
                   + [(b, 1, device) for device, _a, b in gaps])
    active: dict[str, int] = {}
    found: list[SiteWideOutage] = []
    opened: datetime | None = None
    seen: set[str] = set()
    for at, kind, device in marks:
        if kind == 0:
            active[device] = active.get(device, 0) + 1
        if len(active) >= SITE_WIDE_AT:
            opened = opened or at
            seen.update(active)
        if kind == 1:
            active[device] -= 1
            if not active[device]:
                del active[device]
        if opened is not None and len(active) < SITE_WIDE_AT:
            found.append(SiteWideOutage(start=opened, end=at, devices=tuple(sorted(seen))))
            opened, seen = None, set()
    return found


def _outside(start: datetime, end: datetime, outages: list[SiteWideOutage],
             ends: list[datetime]) -> float | None:
    """The seconds of a gap outside the site's outages; None when nothing of it is outside, so
    it is no gap of the scanner's own. `outages` are the site's, in time order and apart, and
    `ends` their ends, so only the outages the gap touches are looked at (review of chunk 423).
    (09:00-10:00, outage 09:55-10:05) -> 3300.0 ; (a one-call gap at 09:57 in that outage) ->
    None ; (no outage) -> its whole length"""
    inside, is_covered = 0.0, False
    for index in range(bisect_left(ends, start), len(outages)):
        outage = outages[index]
        if outage.start > end:
            break
        inside += max(0.0, (min(end, outage.end) - max(start, outage.start)).total_seconds())
        is_covered = is_covered or (outage.start <= start and end <= outage.end)
    seconds = (end - start).total_seconds() - inside
    if seconds > 0:
        return seconds
    return None if is_covered else 0.0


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
