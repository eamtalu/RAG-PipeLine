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
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config.database import async_session
from app.persistence.models.handheld_telemetry import HandheldEvent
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
    local_minutes: int
    local_gaps: int
    longest_minutes: int

    @property
    def needs_check(self) -> bool:
        """Whether the device-health rule says this scanner should be checked.

        >>> DeviceOffline("H07", "BRI", 60, 1, 60).needs_check, DeviceOffline("H07", "BRI", 2, 3, 1).needs_check
        (True, True)
        >>> DeviceOffline("H07", "BRI", 59, 2, 40).needs_check
        False
        """
        return self.local_minutes >= CHECK_MINUTES or self.local_gaps >= CHECK_GAPS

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
              has_data: bool, is_complete: bool) -> HandheldOfflineReport:
    """The report from the Scanners page's timeline of the window.

    (H07 alone cut off 28 min) -> H07 28 local minutes, 1 gap, no outage ; (H02, H05, H07 cut off
    together 10 min) -> no local minutes, one outage of 10 min
    """
    # Step 1: Every gap with its scanner, so each can be judged against all the others
    gaps = [(scanner["device"], datetime.fromisoformat(cut["from"]),
             datetime.fromisoformat(cut["to"]))
            for scanner in timeline["scanners"] for cut in scanner["cuts"]]
    # Step 2: A gap is site-wide when enough scanners were cut off at some moment inside it,
    # because then the network or the server failed, not this scanner
    wide = [gap for gap in gaps if _most_at_once_during(gap, gaps) >= SITE_WIDE_AT]
    # Step 3: Each scanner's own gaps, so its check rests on what only it went through
    devices = []
    for scanner in timeline["scanners"]:
        own = [(a, b) for device, a, b in gaps
               if device == scanner["device"] and (device, a, b) not in wide]
        lengths = [(b - a).total_seconds() / 60 for a, b in own]
        devices.append(DeviceOffline(device=scanner["device"], site=scanner.get("site"),
                                     local_minutes=round(sum(lengths)), local_gaps=len(own),
                                     longest_minutes=round(max(lengths, default=0))))
    return HandheldOfflineReport(site_id=site_id, start=start, end=end, has_data=has_data,
                                 is_complete=is_complete, devices=tuple(devices),
                                 outages=_outages(wide))


def _most_at_once_during(gap: tuple, gaps: list[tuple]) -> int:
    """The most scanners cut off at one moment within a gap, the gap's own scanner included.

    A count is taken where the gap starts and wherever another gap starts inside it, because
    the number cut off only rises at a start. (H07 14:00-14:10; H02 and H05 from 14:05) -> 3
    """
    _device, start, end = gap
    moments = [start] + [a for _d, a, _b in gaps if start < a <= end]
    return max(len({d for d, a, b in gaps if a <= moment <= b}) for moment in moments)


def _outages(wide: list[tuple]) -> tuple[SiteWideOutage, ...]:
    """The site-wide gaps joined where they overlap, in time order, each with its scanners.

    (H02, H05, H07 each 14:05-14:15) -> one outage 14:05-14:15 of three scanners
    """
    outages: list[list] = []
    for device, start, end in sorted(wide, key=lambda gap: (gap[1], gap[2])):
        if outages and start <= outages[-1][1]:
            outages[-1][1] = max(outages[-1][1], end)
            outages[-1][2].add(device)
        else:
            outages.append([start, end, {device}])
    return tuple(SiteWideOutage(start=a, end=b, devices=tuple(sorted(found)))
                 for a, b, found in outages)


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
                                     is_cut=is_cut(r.event, r.failure, r.status))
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
    # a scope over every site reads every warehouse; one with no pair reads nothing
    if places is None:
        warehouses = [site_id] if site_id else None
    elif any(warehouse is None for _company, warehouse in places):
        warehouses = None
    else:
        warehouses = sorted({warehouse for _company, warehouse in places})
    async with session_factory() as db:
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
    timeline = await asyncio.to_thread(scanner_timeline.build, events, start=start, end=end)
    return report_of(timeline, site_id=site_id, start=start, end=end, has_data=has_data,
                     is_complete=is_complete)
