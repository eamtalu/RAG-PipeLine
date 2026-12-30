"""Chunk 427: when the next pass of the Floor rows starts.

A pass used to start a fixed minute after the one before, whatever had happened. It now starts when
the analytics store has folded something new for a customer whose floor is drawn: its revision
moves in the same commit as every fold. Two limits stand around that: a pass never starts sooner
after the one before than the shortest gap, and it starts at the latest after the longest wait,
so a mark that fails to move, or cannot be read, cannot freeze the floor. Used by the consumer's
floor loop (`app/teams_consumer.py`).
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Iterable

from sqlalchemy import select

from app.persistence.models.analytics_tenant_state import AnalyticsTenantState

logger = logging.getLogger(__name__)

Marks = dict[str, int]


def is_pass_due(waited: float, *, has_news: bool, shortest: float, longest: float) -> bool:
    """Whether the next pass should start, so many seconds after the one before began.

    >>> is_pass_due(3, has_news=True, shortest=5, longest=60), is_pass_due(6, has_news=True, shortest=5, longest=60)
    (False, True)
    >>> is_pass_due(59, has_news=False, shortest=5, longest=60), is_pass_due(60, has_news=False, shortest=5, longest=60)
    (False, True)
    """
    return waited >= longest or (has_news and waited >= shortest)


async def newest_marks(customer_codes: Iterable[str], *, session_factory=None) -> Marks:
    """The analytics revision of each customer that has one. It is one small read, in a session that
    is closed at once, because it is asked every two seconds for as long as the consumer runs.

    (acme folded four times) -> {"acme": 4} ; (a customer with no analytics yet, or no customer) -> {}
    """
    from app.config.database import async_session

    codes = sorted(set(customer_codes))
    if not codes:
        return {}
    async with (session_factory or async_session)() as db:
        found = await db.execute(select(AnalyticsTenantState.customer_code, AnalyticsTenantState.revision)
                                 .where(AnalyticsTenantState.customer_code.in_(codes)))
        return {code: revision for code, revision in found.all()}


async def marks_or_none(customer_codes: Iterable[str], *, session_factory=None) -> Marks | None:
    """The marks before a pass, or None when they cannot be read: then there is nothing to compare
    with, and the next pass starts after the longest wait.

    (database answers) -> {"acme": 4} ; (database away) -> None, and one line in the log
    """
    try:
        return await newest_marks(customer_codes, session_factory=session_factory)
    except Exception:
        logger.exception("teams.floor_marks_failed")
        return None


async def wait_for_next_pass(seen: Marks | None, *, began: float, read_marks: Callable[[], Awaitable[Marks]],
                             pause: Callable[[float], Awaitable[bool]], clock: Callable[[], float],
                             shortest: float, longest: float, watch: float) -> None:
    """Return when the next pass is due, or at once when the consumer stops. `seen` are the marks
    read before the last pass, `pause` waits so many seconds and says whether the consumer stops.

    (new lines 11 s after the pass began, looks every 2 s) -> returns at 12 s ; (new lines after 1 s,
    shortest 5) -> at 5 s ; (nothing new, longest 60) -> at 60 s ; (the marks cannot be read) -> at 60 s
    """
    has_news = False
    while True:
        waited = clock() - began
        if is_pass_due(waited, has_news=has_news, shortest=shortest, longest=longest):
            return
        # Step 1: Wait until the next look, but not past the moment a pass is due anyway, otherwise
        # news seen at 4 s would wait until 6 s where 5 s is allowed
        due_in = (shortest if has_news else longest) - waited
        if await pause(max(min(watch, due_in), 0.0)):
            return
        # Step 2: Ask only until there is news, because one changed mark is all a pass needs to
        # know; and not once the longest wait is over, because then the pass starts whatever it says
        if has_news or seen is None or clock() - began >= longest:
            continue
        try:
            has_news = await read_marks() != seen
        except Exception:
            # the longest wait still starts the pass, so a database that is away costs a minute at most
            logger.exception("teams.floor_marks_failed")
