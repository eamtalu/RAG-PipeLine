"""Source first, signal second (chunk 275, edge step 76; owner's rule of 3 Dec 2026).

A Teams alert (`teams_notifications`) or a channel card (`notification_deliveries`) is written with
its source and held as `awaiting_source`. A mirror that has just written a source row calls one of
the functions below with what that row provably contains, and only the signals whose own change is
in it are released to their senders. A failed write releases nothing; the next good write does.
Used by the tasks, watchlist, access and advisories mirrors.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Iterable
from datetime import datetime

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.persistence.models.notification import DeliveryStatus, NotificationDelivery
from app.persistence.models.notification import NotificationEvent as EventRow
from app.persistence.models.teams_notification import TeamsNotification

logger = logging.getLogger(__name__)

AWAITING = "awaiting_source"
#: The Teams alerts whose source is a routine run, and the one whose source is a watch event.
RUN_KINDS = ("routine_ran", "reminder_due", "routine_paused")
WATCH_KINDS = ("watch_alert",)
#: The welcomes, whose source is the person's own access row.
WELCOME_KINDS = ("user_welcome", "access_restored")


async def release_alerts(db: AsyncSession, customer_code: str, *, kinds: Iterable[str],
                         subject_ids: Iterable[str]) -> int:
    """Queue the held alerts of these kinds whose subject the written row contains; how many.

    (run 9 written, routine_ran for run 9 held) -> 1 ; (run 9 not in the row) -> 0
    """
    subjects = [str(s) for s in subject_ids]
    if not subjects:
        return 0
    result = await db.execute(update(TeamsNotification).where(
        TeamsNotification.customer_code == customer_code, TeamsNotification.status == AWAITING,
        TeamsNotification.kind.in_(tuple(kinds)), TeamsNotification.subject_id.in_(subjects),
    ).values(status="queued"))
    released = result.rowcount or 0
    if released:
        logger.info("signals.released customer=%s kind=alert count=%s", customer_code, released)
    return released


async def release_welcomes(db: AsyncSession, customer_code: str,
                           written: dict[uuid.UUID, datetime]) -> int:
    """Queue the held welcomes whose person's row was written at or after the welcome's change.

    (Jo's row written as of 10:00:05, welcome of 10:00:05) -> 1 ; (row read at 10:00:04) -> 0
    """
    if not written:
        return 0
    rows = (await db.execute(select(TeamsNotification).where(
        TeamsNotification.customer_code == customer_code, TeamsNotification.status == AWAITING,
        TeamsNotification.kind.in_(WELCOME_KINDS),
        TeamsNotification.user_id.in_(list(written))))).scalars()
    # the user row's updated_at is the change the welcome was written with, so a row read before
    # that commit carries an older one and proves nothing
    ready = [row.id for row in rows if written[row.user_id] >= row.created_at]
    if ready:
        await db.execute(update(TeamsNotification).where(TeamsNotification.id.in_(ready))
                         .values(status="queued"))
        logger.info("signals.released customer=%s kind=welcome count=%s", customer_code, len(ready))
    return len(ready)


async def release_cards(db: AsyncSession, customer_code: str, *, key: str,
                        source_ids: Iterable[str]) -> int:
    """Let the held channel cards go whose event names a written source by `key`; how many.

    (key "advisory_id", advisory a-1 written, its card held) -> 1 ; (a-1 not written) -> 0
    """
    ids = [str(s) for s in source_ids]
    if not ids:
        return 0
    events = select(EventRow.id).where(EventRow.customer_code == customer_code,
                                       EventRow.payload[key].astext.in_(ids))
    result = await db.execute(update(NotificationDelivery).where(
        NotificationDelivery.status == AWAITING, NotificationDelivery.event_id.in_(events),
    ).values(status=DeliveryStatus.pending.value))
    released = result.rowcount or 0
    if released:
        logger.info("signals.released customer=%s kind=card count=%s", customer_code, released)
    return released


#: The channel cards that report something the app shows, and the payload key naming it.
SOURCE_KEY_OF = {"advisory": "advisory_id", "schedule": "run_id"}


def waits_for_source(event_type: str, payload: dict | None) -> bool:
    """Whether a channel card reports something the app shows, so it must wait for it.

    >>> waits_for_source("advisory", {"advisory_id": "a-1"}), waits_for_source("schedule", {"run_id": "r"})
    (True, True)
    >>> waits_for_source("channel_test", {"run_id": "r"}), waits_for_source("advisory", None)
    (False, False)
    """
    key = SOURCE_KEY_OF.get(event_type)
    return bool(key and payload and payload.get(key))
