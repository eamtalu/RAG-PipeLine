"""Chunk 431: whether the warehouse log is still being read, for the Floor page.

The page shows when the newest scan was. When that is hours old, a person cannot tell a quiet
floor from a feed that has stopped; this says since when every source of the log has answered.
A source is one folder of log files on a warehouse server, read again every few seconds.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime


@dataclass(frozen=True, slots=True)
class LogSource:
    """One source of the warehouse log that is switched on: when it last answered, and how many
    seconds lie between two readings of it."""

    last_ok_at: datetime | None
    every_seconds: float


def pulse_row(sources: Iterable[LogSource]) -> dict:
    """What the page needs to know about the reading of the log: how many sources are switched
    on, the moment since which every one of them has answered, and the longest wait between two
    readings. The slowest source decides, because a floor is only known as far as its last one.

    >>> from datetime import timezone
    >>> at = lambda minute: datetime(2026, 12, 31, 15, minute, tzinfo=timezone.utc)
    >>> pulse_row([LogSource(at(46), 10.0), LogSource(at(20), 60.0)])
    {'log_sources': 2, 'log_read_at': '2026-12-31T15:20:00+00:00', 'log_read_every': 60.0}
    >>> pulse_row([LogSource(at(46), 10.0), LogSource(None, 10.0)])["log_read_at"] is None
    True
    >>> pulse_row([])
    {'log_sources': 0, 'log_read_at': None, 'log_read_every': None}
    """
    found = list(sources)
    answered = [source.last_ok_at for source in found]
    # one source that never answered leaves nothing to say about the log as a whole
    read_at = min(answered) if found and all(answered) else None
    return {"log_sources": len(found),
            "log_read_at": read_at.isoformat() if read_at else None,
            "log_read_every": max(source.every_seconds for source in found) if found else None}
