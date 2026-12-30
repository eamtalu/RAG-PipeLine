"""What was read is kept, so a pass reads only the newest part again (chunk 426).

The stock of a place needs a week of balances and its usual use a month of scans. Reading those
each minute would keep the database busy for a page nobody may have open.

Chunk 427: a window also says from which moment its records changed in the last read, so a pass
can leave alone every row that was built from older records only.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from typing import Generic, Protocol, TypeVar


class HappenedAt(Protocol):
    at: int


T = TypeVar("T", bound=HappenedAt)

#: Lines arrive about a minute late, and a call is stitched together after its first line.
OVERLAP = timedelta(minutes=30)
#: What is read again less often: (every, how far back). Lines held up by an outage arrive hours
#: late, and a log loaded by hand days late, so a few times a day everything is read again.
REREADS = ((timedelta(hours=1), timedelta(hours=26)), (timedelta(hours=6), timedelta.max))


class RollingWindow(Generic[T]):
    """The records of the last `keep`, brought up to date by reading only what may have changed."""

    def __init__(self, *, keep: timedelta, step: timedelta) -> None:
        #: One read covers at most `step`, because the log tables are slow over long periods.
        self._keep, self._step = keep, step
        self._held: list[T] = []
        #: The moment of the earliest record the last `up_to` added, took away or changed; None
        #: when it brought the same records again.
        self.changed_from: int | None = None
        self._read_to: datetime | None = None
        self._reread_at: dict[timedelta, datetime] = {}
        self._lock = asyncio.Lock()

    async def up_to(self, now: datetime, read: Callable[[datetime, datetime], Awaitable[list[T]]]) -> list[T]:
        """Everything of the last `keep` in time order, after reading the newest part again.

        (first call) -> reads all of `keep` in steps ; (a minute later) -> reads the last 31 minutes ;
        (six hours later) -> all of `keep` again ; (a read fails) -> raises, and what was held stays ;
        (a new line at 02:10) -> `changed_from` is 02:10 ; (the same lines again) -> `changed_from` is None
        """
        async with self._lock:
            # Step 1: Choose how far back to read, so that late lines are found without reading a month
            due = {every: back for every, back in REREADS
                   if every not in self._reread_at or now - self._reread_at[every] >= every}
            # A record knows only its second, so a cut inside a second would keep it and read it again
            oldest = (now - self._keep).replace(microsecond=0)
            back = max(due.values(), default=OVERLAP)
            start = oldest if self._read_to is None or self._read_to - oldest <= back else (
                self._read_to - back).replace(microsecond=0)
            # Step 2: Read before anything is changed, otherwise a failed read would leave a hole
            fresh: list[T] = []
            since = start
            while since < now:
                until = min(since + self._step, now)
                fresh += await read(since, until)
                since = until
            # Step 3: The part read again replaces what was held of it, because a call read half
            # stitched must not stand beside its finished self
            self._held, self.changed_from = await asyncio.to_thread(
                _joined, self._held, fresh, oldest.timestamp(), start.timestamp())
            self._read_to = now
            self._reread_at |= dict.fromkeys(due, now)
            return list(self._held)


def _joined(held: list[T], fresh: list[T], oldest: float, start: float) -> tuple[list[T], int | None]:
    """What was held from `oldest` up to `start`, then what was read again, in time order; and the
    moment from which the part read again differs from what was held of it."""
    again = sorted(fresh, key=lambda one: one.at)
    before = [one for one in held if one.at >= start]
    return [one for one in held if oldest <= one.at < start] + again, first_difference(before, again)


def first_difference(before: list[T], again: list[T]) -> int | None:
    """The moment of the earliest record that is in one of two time-ordered lists and not at the same
    place in the other; None when they hold the same records.

    >>> from types import SimpleNamespace as R
    >>> a, b, c = R(at=1), R(at=2), R(at=3)
    >>> first_difference([a, b], [a, b]), first_difference([a, b], [a, b, c]), first_difference([a, b, c], [a, c])
    (None, 3, 2)
    >>> first_difference([], [])
    """
    for held, read in zip(before, again):
        if held != read:
            return min(held.at, read.at)
    longer = before if len(before) > len(again) else again
    return longer[min(len(before), len(again))].at if len(before) != len(again) else None
