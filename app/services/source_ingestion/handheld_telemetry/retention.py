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
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from sqlalchemy import text

from app.config.database import async_session
from app.services.source_ingestion.handheld_telemetry import storage
from app.settings import settings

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
        device_names |= set(emptied)

        # Step 4: The same for the handhelds, including the one a session named before it was
        # recomputed, otherwise that handheld would go on counting a session it lost.
        devices_removed = await storage.refresh_devices(db, customer_code, sorted(device_names))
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


async def prune_once(now: datetime | None = None) -> dict[str, int]:
    """One retention pass over all data spaces, bounded in batches; returns what was removed.

    (nothing older than the retention) -> all zeros ; (7000 expired events, batch 5000) -> two
    batches, {"events": 7000, ...}. What a pass does not reach, the next hourly pass takes.
    """
    cutoff = (now or datetime.now(timezone.utc)) - timedelta(
        days=settings.handheld_events_retention_days)
    pruned = {"events": 0, "sessions": 0, "devices": 0, "rejected_lines": 0}
    batches_left = max(1, settings.handheld_retention_max_batches)

    # Step 1: Events, one data space at a time, because a batch runs under that data space's
    # lock and must not make another data space's ingestion wait.
    for customer_code in await _data_spaces_with_expired_events(cutoff):
        while batches_left > 0:
            batches_left -= 1
            events, sessions, devices = await _prune_events_batch(customer_code, cutoff)
            pruned["events"] += events
            pruned["sessions"] += sessions
            pruned["devices"] += devices
            if events < settings.handheld_retention_batch_rows:
                break
        if batches_left <= 0:
            break

    # Step 2: Refused lines, which belong to no summary and need no lock.
    for _ in range(max(1, settings.handheld_retention_max_batches)):
        lines = await _prune_rejected_lines_batch(cutoff)
        pruned["rejected_lines"] += lines
        if lines < settings.handheld_retention_batch_rows:
            break
    return pruned
