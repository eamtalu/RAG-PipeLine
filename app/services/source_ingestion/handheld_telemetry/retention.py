"""Retention of handheld telemetry: old events are deleted, and the summaries follow.

`handheld_events` is the one log table that is not partitioned by day, so its old rows cannot be
dropped with their partition; they are deleted in small batches by the hourly partition worker
tick (`workers/log_partition_worker.py`).

Age is counted from `ingested_at`, the moment WE stored the row, never from `device_at`: that is
the handheld's own clock, and a handheld set to next year must not keep its rows forever, nor one
set to last year lose them at once.

A batch belongs to ONE data space and runs under that data space's telemetry lock
(`storage.lock_data_space`), the same lock ingestion takes, so the two never recompute a
summary from events that lack the other's change. After a batch the sessions that lost events
are recomputed from what is left, a session with nothing left is removed, and the same for the
handhelds of those sessions, so the summaries never count an event that is gone. Refused lines
are pruned by their own `created_at`.

A pass has a fixed number of batches and the data spaces share them in turns, one batch each,
and the next pass starts after the data space that was served last. Otherwise the first name
in the list would spend every pass while it has a backlog and the others would never be pruned.
A data space whose batch fails is logged and left for the next pass; it has had its turn, so a
data space that fails every time cannot hold up the others or the refused lines either.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import text

from app.config.database import async_session
from app.services.source_ingestion.handheld_telemetry import storage
from app.settings import settings

logger = logging.getLogger(__name__)

_DATA_SPACES_WITH_EXPIRED_EVENTS = text("""
    SELECT DISTINCT customer_code FROM handheld_events WHERE ingested_at < :cutoff
""")

_DELETE_EVENTS = text("""
    DELETE FROM handheld_events
    WHERE id IN (SELECT id FROM handheld_events
                 WHERE customer_code = :customer_code AND ingested_at < :cutoff
                 LIMIT :batch_rows)
    RETURNING session_id
""")

_DELETE_EMPTY_SESSIONS = text("""
    DELETE FROM handheld_sessions s
    WHERE s.customer_code = :customer_code AND s.session_id = ANY(:session_ids)
      AND NOT EXISTS (SELECT 1 FROM handheld_events e
                      WHERE e.customer_code = s.customer_code AND e.session_id = s.session_id)
    RETURNING s.device_name
""")

_DELETE_REJECTED_LINES = text("""
    DELETE FROM source_rejected_lines
    WHERE id IN (SELECT id FROM source_rejected_lines WHERE created_at < :cutoff
                 LIMIT :batch_rows)
""")


# The data space that got the last batch, so the next pass starts after it. It lives in the
# one partition worker process; after a restart the turns simply start from the first name.
_served_last: str | None = None


def _in_turn_order(customer_codes: list[str], served_last: str | None) -> list[str]:
    """The data spaces by name, starting after the one that was served last.

    >>> _in_turn_order(["tmp-test", "tmp-live", "acme"], "tmp-live")
    ['tmp-test', 'acme', 'tmp-live']
    >>> _in_turn_order(["tmp-test", "tmp-live"], None)
    ['tmp-live', 'tmp-test']
    >>> _in_turn_order(["tmp-test", "acme"], "tmp-live")
    ['tmp-test', 'acme']
    """
    by_name = sorted(customer_codes)
    if served_last is None:
        return by_name
    return ([c for c in by_name if c > served_last] + [c for c in by_name if c <= served_last])


async def _data_spaces_with_expired_events(cutoff: datetime) -> list[str]:
    """The data spaces that have at least one event past the retention, in a stable order."""
    async with async_session() as db:
        return sorted((await db.execute(
            _DATA_SPACES_WITH_EXPIRED_EVENTS, {"cutoff": cutoff})).scalars().all())


async def _prune_events_batch(customer_code: str, cutoff: datetime) -> tuple[int, int, int]:
    """Delete one batch of a data space's expired events and bring its summaries in step.

    One transaction. Returns (events deleted, sessions removed, handhelds removed).
    """
    async with async_session() as db:
        # Step 1: Take this data space's telemetry before deleting anything, otherwise a range
        # being ingested right now and this pass would each recompute a session from events
        # that lack the other's change, and the later write would store a wrong count.
        await storage.lock_data_space(db, customer_code)

        # Step 2: Delete a bounded batch, because one DELETE of everything expired would hold
        # its locks and its transaction for as long as the backlog is big.
        lost_an_event = (await db.execute(_DELETE_EVENTS, {
            "customer_code": customer_code, "cutoff": cutoff,
            "batch_rows": settings.handheld_retention_batch_rows})).scalars().all()
        session_ids = sorted(set(lost_an_event))

        # Step 3: Recompute the sessions that lost events and remove those left with none, in
        # the same transaction, otherwise a session would for a while count events that are gone.
        device_names = set(await storage.refresh_sessions(db, customer_code, session_ids))
        emptied = (await db.execute(
            _DELETE_EMPTY_SESSIONS,
            {"customer_code": customer_code, "session_ids": session_ids})).scalars().all()
        device_names |= {name for name in emptied if name is not None}

        # Step 4: The same for the handhelds, including the one a session named before it was
        # recomputed, otherwise that handheld would go on counting a session it lost.
        devices_removed = await storage.refresh_devices(db, customer_code, sorted(device_names))

        # Step 5: Sessions left or lost their app start, so the server a source usually shows
        # may be another one now; the marks follow, otherwise a session would stay marked
        # against a majority that is gone.
        if session_ids:
            await storage.flag_sessions_on_other_servers(
                db, customer_code, await storage.sources_with_sessions(db, customer_code))
        await db.commit()
    return len(lost_an_event), len(emptied), devices_removed


async def _prune_rejected_lines_batch(cutoff: datetime) -> int:
    """Delete one batch of expired refused lines; returns how many."""
    async with async_session() as db:
        deleted = (await db.execute(
            _DELETE_REJECTED_LINES,
            {"cutoff": cutoff, "batch_rows": settings.handheld_retention_batch_rows})).rowcount
        await db.commit()
    return deleted or 0


async def _prune_events_in_turns(cutoff: datetime, pruned: dict[str, int]) -> None:
    """Spend one pass's batches on the data spaces in turns, adding what was removed to `pruned`.

    (tmp-live and tmp-test both with a backlog, 2 batches) -> one batch each ; (3 data spaces,
    2 batches) -> two are served, and the next pass starts with the third.
    """
    global _served_last
    # Step 1: Start after the data space served last, otherwise with more data spaces than
    # batches the same first names would be served on every pass.
    waiting = _in_turn_order(await _data_spaces_with_expired_events(cutoff), _served_last)
    batches_left = max(1, settings.handheld_retention_max_batches)

    # Step 2: One batch per data space, then the next one, because a data space with a large
    # backlog would otherwise spend the whole pass and the others would never be pruned.
    while waiting and batches_left > 0:
        customer_code = waiting.pop(0)
        batches_left -= 1
        # Step 3: The turn is spent before the batch runs, otherwise a data space whose batch
        # fails every time would be first again on every pass and the others never reached.
        _served_last = customer_code
        removed = await _try_prune_events_batch(customer_code, cutoff)
        if removed is None:
            continue
        events, sessions, devices = removed
        pruned["events"] += events
        pruned["sessions"] += sessions
        pruned["devices"] += devices
        # Step 4: A full batch means there may be more, so it joins the end of the line.
        if events >= settings.handheld_retention_batch_rows:
            waiting.append(customer_code)


async def _try_prune_events_batch(
        customer_code: str, cutoff: datetime) -> tuple[int, int, int] | None:
    """One batch of a data space, or None when it failed; the failure is logged, not raised.

    (batch ran) -> (2, 0, 0) ; (statement timeout, lock wait, lost connection) -> None.
    """
    try:
        return await _prune_events_batch(customer_code, cutoff)
    except Exception:
        # The batch's transaction is rolled back as a whole, so nothing is half pruned; the
        # next pass tries this data space again when its turn comes.
        logger.exception("handheld.retention_batch_failed customer_code=%s", customer_code)
        return None


async def prune_once(now: datetime | None = None) -> dict[str, int]:
    """One retention pass over all data spaces, bounded in batches; returns what was removed.

    (nothing older than the retention) -> all zeros ; (7000 expired events, batch 5000) -> two
    batches, {"events": 7000, ...}. What a pass does not reach, the next hourly pass takes.
    """
    cutoff = (now or datetime.now(timezone.utc)) - timedelta(
        days=settings.handheld_events_retention_days)
    pruned = {"events": 0, "sessions": 0, "devices": 0, "rejected_lines": 0}

    # Step 1: Events, one data space at a time, because a batch runs under that data space's
    # lock and must not make another data space's ingestion wait.
    await _prune_events_in_turns(cutoff, pruned)

    # Step 2: Refused lines, which belong to no summary and need no lock.
    for _ in range(max(1, settings.handheld_retention_max_batches)):
        lines = await _prune_rejected_lines_batch(cutoff)
        pruned["rejected_lines"] += lines
        if lines < settings.handheld_retention_batch_rows:
            break
    return pruned
