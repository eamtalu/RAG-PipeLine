"""When a night starts and ends: noon to noon at the site, because a night shift crosses midnight."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, time, timedelta, tzinfo

NOON = time(12)
DAY = 86_400


@dataclass(frozen=True, slots=True)
class Night:
    """One night in seconds since 1970; `end` is the next noon and belongs to the next night."""

    start: int
    end: int

    def has(self, at: int) -> bool:
        """Whether a moment falls in this night.

        >>> Night(100, 200).has(100), Night(100, 200).has(200)
        (True, False)
        """
        return self.start <= at < self.end


def night_of(moment: datetime, zone: tzinfo) -> Night:
    """The night a moment belongs to, by the site's own clock.

    >>> from datetime import timezone
    >>> night = night_of(datetime(2026, 1, 2, 3, tzinfo=timezone.utc), timezone.utc)
    >>> datetime.fromtimestamp(night.start, timezone.utc).isoformat()
    '2026-01-01T12:00:00+00:00'
    """
    local = moment.astimezone(zone)
    # Step 1: Count in calendar days, not in 24 hours, otherwise the clock change would move noon
    day = local.date() if local.time() >= NOON else local.date() - timedelta(days=1)
    first, last = (datetime.combine(day + timedelta(days=n), NOON, tzinfo=zone) for n in (0, 1))
    return Night(int(first.timestamp()), int(last.timestamp()))


def night_before(night: Night, zone: tzinfo) -> Night:
    """The night that ended when this one started.

    >>> from datetime import timezone
    >>> night_before(Night(129600, 216000), timezone.utc)
    Night(start=43200, end=129600)
    """
    return night_of(datetime.fromtimestamp(night.start - 1, zone), zone)
