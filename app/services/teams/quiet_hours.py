"""A person's quiet hours for the Teams bell (program step 3, slice 4b).

A person may set a daily range, in their customer's time zone, in which the bell stays silent.
`end_of_quiet` says when the range they are in ends; `hold_until_for` reads the person's own
setting and answers the same for "now". Used by `bell.queue`, which writes the answer on the
notification so that delivery can leave it alone until then.
"""

from __future__ import annotations

from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.persistence.models.preference import Preference
from app.persistence.repositories.customer_repository import get_customer_timezone

AREA = "notify"


def end_of_quiet(now: datetime, quiet_from: str | None, quiet_to: str | None,
                 tz: ZoneInfo) -> datetime | None:
    """When the quiet range that `now` falls in ends, in UTC; None when `now` is not quiet.

    >>> london = ZoneInfo("Europe/London")
    >>> at = lambda h, m=0: datetime(2026, 11, 30, h, m, tzinfo=timezone.utc)
    >>> end_of_quiet(at(22, 30), "18:00", "07:00", london)
    datetime.datetime(2026, 12, 1, 7, 0, tzinfo=datetime.timezone.utc)
    >>> end_of_quiet(at(6), "18:00", "07:00", london)
    datetime.datetime(2026, 11, 30, 7, 0, tzinfo=datetime.timezone.utc)
    >>> end_of_quiet(at(12), "18:00", "07:00", london), end_of_quiet(at(22), None, None, london)
    (None, None)
    """
    if not quiet_from or not quiet_to:
        return None
    start, end = time.fromisoformat(quiet_from), time.fromisoformat(quiet_to)
    local = now.astimezone(tz)
    clock = local.time().replace(tzinfo=None)
    # Step 1: Decide on which local day the range ends: a range across midnight that has
    # already started ends tomorrow, every other quiet moment ends today
    if start < end:
        if not start <= clock < end:
            return None
        end_day = local.date()
    elif clock >= start:
        end_day = local.date() + timedelta(days=1)
    elif clock < end:
        end_day = local.date()
    else:
        return None
    # Step 2: Build the end as a wall-clock time of that day in the customer's zone, because
    # "07:00" must stay 07:00 on the morning after the clocks changed
    return datetime.combine(end_day, end, tzinfo=tz).astimezone(timezone.utc)


async def hold_until_for(db: AsyncSession, customer_code: str, object_id: str, *,
                         now: datetime) -> datetime | None:
    """Until when a notification for this person must wait; None when it can go at once.

    (Sam is quiet 18:00 to 07:00, it is 22:30) -> tomorrow 07:00 ; (it is noon) -> None ;
    (Sam set no quiet hours) -> None
    """
    chosen = (await db.execute(select(Preference.settings).where(
        Preference.customer_code == customer_code, Preference.subject_kind == "user",
        Preference.subject_id == object_id, Preference.area == AREA))).scalar_one_or_none() or {}
    if not chosen.get("quiet_from") or not chosen.get("quiet_to"):
        return None
    tz = ZoneInfo(await get_customer_timezone(db, customer_code))
    return end_of_quiet(now, chosen["quiet_from"], chosen["quiet_to"], tz)
