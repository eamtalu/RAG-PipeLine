"""Reading handheld telemetry for a screen: which events a request asks for.

Builders used by `app/api/v1/handheld.py` and the Teams Scanners page
(`app/services/teams/scanners_page.py`, chunk 371). What limits a read is the data space, the
time window and the site chosen. The company cannot limit it, because the telemetry log carries
none. `warehouses_of_site` is the one database read here: both readers turn a site into its
warehouses the same way.
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import ColumnElement, and_, exists, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.persistence.models.handheld_telemetry import HandheldEvent, HandheldSession
from app.persistence.repositories.site_repository import SiteRepository

#: Said with every list, so nobody reads a company into it that is not there.
NO_COMPANY_NOTE = "handheld logs carry no company, so the company chosen does not limit this list"


async def warehouses_of_site(db: AsyncSession, customer: str,
                              site_id: str | None) -> list[str] | None:
    """The warehouses a chosen site stands for; None when no site was chosen (every site).

    (no site) -> None ; ("BBB" with pairs 701/BBB and 702/BBB) -> ["BBB"] ; (a site with no
    pairs) -> its own id ; (not a site of the data space) -> [], which lists nothing
    """
    if not site_id:
        return None
    if site_id not in {site.site_id for site in await SiteRepository(db).list_active(customer)}:
        return []
    pairs = (await SiteRepository(db).places_of(customer, [site_id])).get(site_id)
    return sorted({warehouse for _company, warehouse in pairs}) if pairs else [site_id]


def day_window(day: date, tz_name: str, hour: int | None) -> tuple[datetime, datetime]:
    """The UTC instants a local day, or one hour of it, begins and ends at.

    >>> lo, hi = day_window(date(2026, 7, 1), "Europe/London", None)
    >>> lo.isoformat(), hi.isoformat()
    ('2026-06-30T23:00:00+00:00', '2026-07-01T23:00:00+00:00')
    >>> lo, hi = day_window(date(2026, 7, 1), "Europe/London", 15)
    >>> lo.isoformat(), hi.isoformat()
    ('2026-07-01T14:00:00+00:00', '2026-07-01T15:00:00+00:00')
    """
    zone = ZoneInfo(tz_name)
    if hour is None:
        start = datetime.combine(day, time.min, tzinfo=zone)
        end = datetime.combine(day + timedelta(days=1), time.min, tzinfo=zone)
    else:
        start = datetime.combine(day, time(hour=hour), tzinfo=zone)
        end = start + timedelta(hours=1)
    return start.astimezone(timezone.utc), end.astimezone(timezone.utc)


#: A call that did not succeed, or a crash: what "failed only" keeps and what a row is marked by.
IS_FAILED: ColumnElement[bool] = or_(
    HandheldEvent.failure.is_not(None),
    HandheldEvent.status >= 400,
    HandheldEvent.event == "app.crash",
)


def at_warehouses(warehouses: list[str]) -> ColumnElement[bool]:
    """Events of these warehouses, and events with no warehouse whose session is at one of them.

    (["BBB"]) -> the lines that say BBB, plus the lines written before sign-in (no warehouse)
    of a session that later signed in at BBB ; ([]) -> nothing
    A crash on the sign-in screen names no site; without the second half it would be missing
    from every site's list.
    """
    session_is_there = exists(select(HandheldSession.session_id).where(
        HandheldSession.customer_code == HandheldEvent.customer_code,
        HandheldSession.session_id == HandheldEvent.session_id,
        HandheldSession.warehouse.in_(warehouses)))
    return or_(HandheldEvent.warehouse.in_(warehouses),
               and_(HandheldEvent.warehouse.is_(None), session_is_there))


def conditions(customer_code: str, *, window: tuple[datetime, datetime],
               warehouses: list[str] | None, user: str | None, device: str | None,
               failed_only: bool) -> list[ColumnElement[bool]]:
    """Every condition of one list request; `warehouses` None is every site.

    ("acme", window=a day, warehouses=None, user="KLEE") -> the day's events of KLEE
    The data space and the time window come first: they are what the index is read by.
    """
    found = [HandheldEvent.customer_code == customer_code,
             HandheldEvent.device_at >= window[0], HandheldEvent.device_at < window[1]]
    if warehouses is not None:
        found.append(at_warehouses(warehouses))
    if user:
        found.append(HandheldEvent.user_name == user)
    if device:
        found.append(HandheldEvent.device_name == device)
    if failed_only:
        found.append(IS_FAILED)
    return found
