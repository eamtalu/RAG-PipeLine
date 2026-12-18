"""Retention of handheld telemetry: old events are deleted, and the summaries follow.

`handheld_events` is the one log table that is not partitioned by day, so its old rows cannot be
dropped with their partition; they are deleted in small batches by the hourly partition worker
tick (`workers/log_partition_worker.py`).

Age is counted from `ingested_at`, the moment WE stored the row, never from `device_at`: that is
the handheld's own clock, and a handheld set to next year must not keep its rows forever, nor one
set to last year lose them at once.

After a batch the sessions that lost events are recomputed from what is left, a session with
nothing left is removed, and the same for the handhelds of those sessions, so the summaries never
count an event that is gone. Refused lines are pruned by their own `created_at`.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta, timezone

from sqlalchemy import text

from app.config.database import async_session
from app.services.source_ingestion.handheld_telemetry import storage
from app.settings import settings

_DELETE_EVENTS = text("""
    DELETE FROM handheld_events
    WHERE id IN (SELECT id FROM handheld_events WHERE ingested_at < :cutoff LIMIT :batch_rows)
    RETURNING customer_code, session_id
""")

_DELETE_EMPTY_SESSIONS = text("""
    DELETE FROM handheld_sessions s
    WHERE s.customer_code = :customer_code AND s.session_id = ANY(:session_ids)
      AND NOT EXISTS (SELECT 1 FROM handheld_events e
                      WHERE e.customer_code = s.customer_code AND e.session_id = s.session_id)
    RETURNING s.device_name
""")

_DELETE_EMPTY_DEVICES = text("""
    DELETE FROM handheld_devices d
    WHERE d.customer_code = :customer_code AND d.device_name = ANY(:device_names)
      AND NOT EXISTS (SELECT 1 FROM handheld_sessions s
                      WHERE s.customer_code = d.customer_code AND s.device_name = d.device_name)
""")

_DELETE_REJECTED_LINES = text("""
    DELETE FROM source_rejected_lines
    WHERE id IN (SELECT id FROM source_rejected_lines WHERE created_at < :cutoff
                 LIMIT :batch_rows)
""")


async def _prune_events_batch(cutoff: datetime) -> tuple[int, int, int]:
    """Delete one batch of expired events and bring their summaries in step, in one transaction.

    Returns (events deleted, sessions removed, handhelds removed).
    """
    async with async_session() as db:
        # Step 1: Delete a bounded batch, because one DELETE of everything expired would hold
        # its locks and its transaction for as long as the backlog is big.
        deleted = (await db.execute(
            _DELETE_EVENTS,
            {"cutoff": cutoff, "batch_rows": settings.handheld_retention_batch_rows})).all()
        sessions_of: dict[str, set[str]] = defaultdict(set)
        for customer_code, session_id in deleted:
            sessions_of[customer_code].add(session_id)

        # Step 2: Recompute the sessions that lost events and remove those left with none, in
        # the same transaction, otherwise a session would for a while count events that are gone.
        sessions_removed = devices_removed = 0
        for customer_code, session_ids in sessions_of.items():
            ids = sorted(session_ids)
            device_names = set(await storage.refresh_sessions(db, customer_code, ids))
            emptied = (await db.execute(
                _DELETE_EMPTY_SESSIONS,
                {"customer_code": customer_code, "session_ids": ids})).scalars().all()
            sessions_removed += len(emptied)
            device_names |= set(emptied)

            # Step 3: The same for the handhelds of those sessions, for the same reason.
            names = sorted(device_names)
            await storage.refresh_devices(db, customer_code, names)
            devices_removed += (await db.execute(
                _DELETE_EMPTY_DEVICES,
                {"customer_code": customer_code, "device_names": names})).rowcount or 0
        await db.commit()
    return len(deleted), sessions_removed, devices_removed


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
    for _ in range(max(1, settings.handheld_retention_max_batches)):
        events, sessions, devices = await _prune_events_batch(cutoff)
        pruned["events"] += events
        pruned["sessions"] += sessions
        pruned["devices"] += devices
        if events < settings.handheld_retention_batch_rows:
            break
    for _ in range(max(1, settings.handheld_retention_max_batches)):
        lines = await _prune_rejected_lines_batch(cutoff)
        pruned["rejected_lines"] += lines
        if lines < settings.handheld_retention_batch_rows:
            break
    return pruned
