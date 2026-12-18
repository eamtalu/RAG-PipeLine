"""Writes parsed handheld telemetry: events, refused lines, and the two summaries.

Everything here is written so that the same lines arriving again, or in another order, end in
the same rows:
- an event is inserted once per `(customer_code, session_id, seq)`;
- a second line that claims a stored identity with other content is not stored and not counted;
  it is handed back so it can be kept as a refused line;
- sessions are recomputed from the stored events and devices from the stored sessions, never
  added to.

Only a fault of ONE record (a value the database refuses) turns a line into a refused line.
Anything else, an outage, a timeout, a lost connection, is raised: the caller's transaction
rolls back and the queue retries the whole range. Used by `ingestor.py`.
"""

from __future__ import annotations

import uuid
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from asyncpg import exceptions as pg_errors
from sqlalchemy import select, text, tuple_, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.persistence.models.handheld_telemetry import HandheldEvent as EventRow
from app.persistence.models.handheld_telemetry import HandheldSession
from app.persistence.models.log_source_object import LogSourceObject
from app.persistence.models.source_rejected_line import SourceRejectedLine
from app.services.source_ingestion.handheld_telemetry.parser import HandheldEvent

#: Rows per INSERT: 36 columns each, far below the driver's limit of 32767 parameters.
INSERT_BATCH = 500

#: Why a second line with a stored identity is refused.
CONFLICT_REASON = "same session and sequence, different content"
#: How a line the database refused is labelled, followed by the database's own reason.
DATABASE_REFUSED = "database refused the record"

_IDENTITY = ("customer_code", "session_id", "seq")


@dataclass(slots=True)
class StoredEvents:
    """What became of the events of one range."""

    inserted: list[HandheldEvent] = field(default_factory=list)
    #: Lines that claimed a known identity with other content.
    conflicting: list[HandheldEvent] = field(default_factory=list)
    #: Lines the database refused, each with the reason it gave.
    refused: list[tuple[HandheldEvent, str]] = field(default_factory=list)


def is_record_error(error: BaseException) -> bool:
    """Whether a database error is about the VALUES of a record, not about the database.

    (NUL in a text, number out of range) -> True ; (timeout, lost connection, deadlock) -> False
    SQLSTATE class 22 is "data exception"; the driver raises the same family before sending when
    it cannot encode a value. Everything else must fail the range so the queue retries it:
    turning an outage into refused lines would throw away good events.
    """
    seen: set[int] = set()
    current: BaseException | None = error
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, (pg_errors.DataError, UnicodeEncodeError)):
            return True
        if str(getattr(current, "sqlstate", "") or "").startswith("22"):
            return True
        current = getattr(current, "orig", None) or current.__cause__
    return False


def _row(event: HandheldEvent, obj: LogSourceObject, server_zone: ZoneInfo, now: datetime) -> dict:
    """One event as the column values of its `handheld_events` row."""
    server_at = event.server_time.replace(tzinfo=server_zone) if event.server_time else None
    return {
        "id": uuid.uuid4(), "customer_code": obj.customer_code, "session_id": event.session_id,
        "seq": event.seq, "line_hash": event.line_hash, "device_at": event.device_at,
        "server_at": server_at, "level": event.level, "event": event.event,
        "event_raw": event.event_raw, "device_name": event.device_name,
        "device_number": event.device_number, "user_name": event.user_name,
        "warehouse": event.warehouse, "company": None,
        "transaction_name": event.transaction_name, "app_version": event.app_version,
        "req_id": event.req_id, "http_method": event.http_method, "path": event.path,
        "api_method": event.api_method, "status": event.status, "total_ms": event.total_ms,
        "ttfb_ms": event.ttfb_ms, "dns_ms": event.dns_ms, "connect_ms": event.connect_ms,
        "req_bytes": event.req_bytes, "resp_bytes": event.resp_bytes,
        "is_conn_reused": event.is_conn_reused, "failure": event.failure,
        "exception": event.exception, "api_error_code": event.api_error_code,
        "attrs": event.attrs, "source_object_id": obj.id, "source_name": obj.source_name,
        "line_number": event.line_number, "ingested_at": now,
    }


async def _insert(db: AsyncSession, rows: list[dict]) -> set[tuple[str, int]]:
    """Insert rows inside a savepoint; returns the (session, seq) of those really inserted."""
    statement = (pg_insert(EventRow).values(rows)
                 .on_conflict_do_nothing(index_elements=list(_IDENTITY))
                 .returning(EventRow.session_id, EventRow.seq))
    async with db.begin_nested():
        return {(session_id, seq) for session_id, seq in (await db.execute(statement)).all()}


def _database_reason(error: BaseException) -> str:
    """The database's own words for a refused record, short enough for the reason column."""
    cause = getattr(error, "orig", None) or error
    words = " ".join(str(cause).split())
    return f"{DATABASE_REFUSED}: {words}"[:160]


async def _insert_batch(db: AsyncSession, batch: list[HandheldEvent], rows: list[dict],
                        stored: StoredEvents) -> set[tuple[str, int]]:
    """Insert one batch; when a record in it is refused, insert its rows one by one instead.

    (500 good rows) -> 500 keys ; (499 good + 1 with a NUL) -> 499 keys, 1 in stored.refused
    """
    # Step 1: Try the whole batch, because one statement per 500 rows is what keeps a 5 MB
    # range fast; the savepoint means a refusal undoes this batch only.
    try:
        return await _insert(db, rows)
    except DBAPIError as error:
        if not is_record_error(error):
            raise

    # Step 2: One record is refused, so find it by inserting each row in its own savepoint;
    # the good rows around it are still stored, and only the refused one becomes a refused line.
    inserted: set[tuple[str, int]] = set()
    for event, row in zip(batch, rows):
        try:
            inserted |= await _insert(db, [row])
        except DBAPIError as error:
            if not is_record_error(error):
                raise
            stored.refused.append((event, _database_reason(error)))
    return inserted


async def _differing_from_stored(db: AsyncSession, customer_code: str,
                                 events: list[HandheldEvent]) -> list[HandheldEvent]:
    """Of lines whose identity is stored, those that are not the stored line.

    A line whose identity is not stored at all is not among them: nothing holds that identity,
    so there is nothing for it to conflict with.
    """
    differing: list[HandheldEvent] = []
    for start in range(0, len(events), INSERT_BATCH):
        part = events[start:start + INSERT_BATCH]
        keys = sorted({(event.session_id, event.seq) for event in part})
        stored_hash = {(session_id, seq): line_hash
                       for session_id, seq, line_hash in (await db.execute(
                           select(EventRow.session_id, EventRow.seq, EventRow.line_hash).where(
                               EventRow.customer_code == customer_code,
                               tuple_(EventRow.session_id, EventRow.seq).in_(keys)))).all()}
        differing += [event for event in part
                      if stored_hash.get((event.session_id, event.seq))
                      not in (None, event.line_hash)]
    return differing


async def store_events(db: AsyncSession, obj: LogSourceObject, server_zone: ZoneInfo,
                       events: list[HandheldEvent]) -> StoredEvents:
    """Store the events of one range once each; returns what was inserted, and what was not.

    (3 new lines) -> 3 inserted ; (the same 3 again) -> 0 inserted, nothing conflicting
    (a line with a stored identity and other content) -> 0 inserted, 1 conflicting
    (two lines with one identity, the first refused by the database) -> the second inserted
    """
    stored = StoredEvents()
    now = datetime.now(timezone.utc)

    # Step 1: Line up the lines of each identity in the order they were read, because one
    # INSERT cannot carry the same key twice and only one line per identity can be stored.
    waiting: dict[tuple[str, int], deque[HandheldEvent]] = {}
    for event in events:
        waiting.setdefault((event.session_id, event.seq), deque()).append(event)

    # Step 2: Offer the first line of every identity; where the database refuses it, offer the
    # next line of that identity in the next round. The first line STORED wins, not the first
    # line read: a refused line has not taken the identity, so the valid line behind it must
    # be tried, not written off as a look-alike.
    candidates = [lines[0] for lines in waiting.values()]
    settled: list[HandheldEvent] = []  # lines whose identity some other line holds
    while candidates:
        next_round: list[HandheldEvent] = []
        for start in range(0, len(candidates), INSERT_BATCH):
            batch = candidates[start:start + INSERT_BATCH]
            refused_before = len(stored.refused)
            inserted_keys = await _insert_batch(
                db, batch, [_row(event, obj, server_zone, now) for event in batch], stored)
            refused = {id(event) for event, _reason in stored.refused[refused_before:]}
            for event in batch:
                lines = waiting[(event.session_id, event.seq)]
                lines.popleft()
                if id(event) in refused:
                    if lines:
                        next_round.append(lines[0])
                    continue
                if (event.session_id, event.seq) in inserted_keys:
                    stored.inserted.append(event)
                else:
                    settled.append(event)  # stored before this range was read
                settled.extend(lines)
                lines.clear()
        candidates = next_round

    # Step 3: Compare every line that was not stored with the line that holds its identity, so
    # a look-alike is reported instead of silently ignored, and an exact repeat is ignored.
    stored.conflicting = await _differing_from_stored(db, obj.customer_code, settled)
    return stored


async def store_rejected_lines(db: AsyncSession, obj: LogSourceObject,
                               lines: list[tuple[int, str, str, str]]) -> int:
    """Keep refused lines, each distinct line and reason once; returns how many were new.

    Each line is (line number, reason, text, hash of the line).
    """
    if not lines:
        return 0
    now = datetime.now(timezone.utc)
    rows = [{"id": uuid.uuid4(), "customer_code": obj.customer_code,
             "log_format": obj.log_format, "line_hash": line_hash, "reason": reason[:160],
             "raw_text": raw_text, "source_object_id": obj.id, "source_name": obj.source_name,
             "remote_path": obj.remote_path, "line_number": line_number, "created_at": now}
            for line_number, reason, raw_text, line_hash in lines]
    new = 0
    for start in range(0, len(rows), INSERT_BATCH):
        statement = (pg_insert(SourceRejectedLine).values(rows[start:start + INSERT_BATCH])
                     .on_conflict_do_nothing(constraint="uq_source_rejected_lines_line")
                     .returning(SourceRejectedLine.id))
        new += len((await db.execute(statement)).all())
    return new


_REFRESH_SESSIONS = text("""
    INSERT INTO handheld_sessions (
        customer_code, session_id, device_name, device_number, user_name, warehouse, app_version,
        server_url, manufacturer, model, os_sdk, build, source_name,
        first_event_at, last_event_at, event_count, updated_at)
    SELECT e.customer_code, e.session_id,
        (array_agg(e.device_name ORDER BY e.seq DESC) FILTER (WHERE e.device_name IS NOT NULL))[1],
        (array_agg(e.device_number ORDER BY e.seq DESC)
            FILTER (WHERE e.device_number IS NOT NULL AND e.device_number <> 0))[1],
        (array_agg(e.user_name ORDER BY e.seq DESC) FILTER (WHERE e.user_name IS NOT NULL))[1],
        (array_agg(e.warehouse ORDER BY e.seq DESC) FILTER (WHERE e.warehouse IS NOT NULL))[1],
        (array_agg(e.app_version ORDER BY e.seq DESC) FILTER (WHERE e.app_version IS NOT NULL))[1],
        (array_agg(left(e.attrs->>'server', 512) ORDER BY e.seq)
            FILTER (WHERE e.event = 'session.app_start'))[1],
        (array_agg(left(e.attrs->>'manufacturer', 64) ORDER BY e.seq)
            FILTER (WHERE e.event = 'session.app_start'))[1],
        (array_agg(left(e.attrs->>'model', 64) ORDER BY e.seq)
            FILTER (WHERE e.event = 'session.app_start'))[1],
        (array_agg(left(e.attrs->>'sdk', 16) ORDER BY e.seq)
            FILTER (WHERE e.event = 'session.app_start'))[1],
        (array_agg(left(e.attrs->>'build', 32) ORDER BY e.seq)
            FILTER (WHERE e.event = 'session.app_start'))[1],
        (array_agg(e.source_name ORDER BY e.seq DESC) FILTER (WHERE e.source_name IS NOT NULL))[1],
        min(e.device_at), max(e.device_at), count(*), now()
    FROM handheld_events e
    WHERE e.customer_code = :customer_code AND e.session_id = ANY(:session_ids)
    GROUP BY e.customer_code, e.session_id
    ON CONFLICT (customer_code, session_id) DO UPDATE SET
        device_name = EXCLUDED.device_name, device_number = EXCLUDED.device_number,
        user_name = EXCLUDED.user_name, warehouse = EXCLUDED.warehouse,
        app_version = EXCLUDED.app_version, server_url = EXCLUDED.server_url,
        manufacturer = EXCLUDED.manufacturer, model = EXCLUDED.model,
        os_sdk = EXCLUDED.os_sdk, build = EXCLUDED.build, source_name = EXCLUDED.source_name,
        first_event_at = EXCLUDED.first_event_at, last_event_at = EXCLUDED.last_event_at,
        event_count = EXCLUDED.event_count, updated_at = EXCLUDED.updated_at
""")

_REFRESH_DEVICES = text("""
    INSERT INTO handheld_devices (
        customer_code, device_name, device_number, manufacturer, model, app_version,
        last_user_name, last_warehouse, session_count, first_seen_at, last_seen_at, updated_at)
    SELECT s.customer_code, s.device_name,
        (array_agg(s.device_number ORDER BY s.last_event_at DESC, s.session_id DESC)
            FILTER (WHERE s.device_number IS NOT NULL))[1],
        (array_agg(s.manufacturer ORDER BY s.last_event_at DESC, s.session_id DESC)
            FILTER (WHERE s.manufacturer IS NOT NULL))[1],
        (array_agg(s.model ORDER BY s.last_event_at DESC, s.session_id DESC)
            FILTER (WHERE s.model IS NOT NULL))[1],
        (array_agg(s.app_version ORDER BY s.last_event_at DESC, s.session_id DESC)
            FILTER (WHERE s.app_version IS NOT NULL))[1],
        (array_agg(s.user_name ORDER BY s.last_event_at DESC, s.session_id DESC)
            FILTER (WHERE s.user_name IS NOT NULL))[1],
        (array_agg(s.warehouse ORDER BY s.last_event_at DESC, s.session_id DESC)
            FILTER (WHERE s.warehouse IS NOT NULL))[1],
        count(*), min(s.first_event_at), max(s.last_event_at), now()
    FROM handheld_sessions s
    WHERE s.customer_code = :customer_code AND s.device_name = ANY(:device_names)
    GROUP BY s.customer_code, s.device_name
    ON CONFLICT (customer_code, device_name) DO UPDATE SET
        device_number = EXCLUDED.device_number, manufacturer = EXCLUDED.manufacturer,
        model = EXCLUDED.model, app_version = EXCLUDED.app_version,
        last_user_name = EXCLUDED.last_user_name, last_warehouse = EXCLUDED.last_warehouse,
        session_count = EXCLUDED.session_count, first_seen_at = EXCLUDED.first_seen_at,
        last_seen_at = EXCLUDED.last_seen_at, updated_at = EXCLUDED.updated_at
""")


async def _handhelds_of(db: AsyncSession, customer_code: str, session_ids: list[str]) -> set[str]:
    """The handhelds these sessions name right now; a session that names none adds nothing."""
    return set((await db.execute(
        select(HandheldSession.device_name).where(
            HandheldSession.customer_code == customer_code,
            HandheldSession.session_id.in_(session_ids),
            HandheldSession.device_name.is_not(None)))).scalars().all())


async def refresh_sessions(db: AsyncSession, customer_code: str,
                           session_ids: list[str]) -> list[str]:
    """Recompute these sessions from their stored events; returns every handheld to recompute.

    That is the handhelds the sessions named BEFORE and the ones they name AFTER: a session
    takes its handheld from its latest line that names one, so new or expired lines can move
    it, and the handheld it left must be recomputed too or it would go on counting a session
    it lost.
    A session with no event left is not recreated; removing its row is retention's job.
    """
    if not session_ids:
        return []
    before = await _handhelds_of(db, customer_code, session_ids)
    await db.execute(_REFRESH_SESSIONS,
                     {"customer_code": customer_code, "session_ids": session_ids})
    return sorted(before | await _handhelds_of(db, customer_code, session_ids))


_DELETE_HANDHELDS_WITHOUT_SESSIONS = text("""
    DELETE FROM handheld_devices d
    WHERE d.customer_code = :customer_code AND d.device_name = ANY(:device_names)
      AND NOT EXISTS (SELECT 1 FROM handheld_sessions s
                      WHERE s.customer_code = d.customer_code AND s.device_name = d.device_name)
""")


async def refresh_devices(db: AsyncSession, customer_code: str, device_names: list[str]) -> int:
    """Recompute these handhelds from their stored sessions; returns how many were removed.

    A handheld no session names any more is removed: its row is a summary of sessions, and a
    summary of none would be a count that nothing backs.
    """
    if not device_names:
        return 0
    params = {"customer_code": customer_code, "device_names": device_names}
    await db.execute(_REFRESH_DEVICES, params)
    return (await db.execute(_DELETE_HANDHELDS_WITHOUT_SESSIONS, params)).rowcount or 0


#: The server most sessions of one source point at. Read from one index, per source.
USUAL_SERVER_OF_SOURCE_SQL = """
    SELECT server_url FROM handheld_sessions
    WHERE customer_code = :customer_code AND source_name = :source_name
      AND server_url IS NOT NULL
    GROUP BY server_url ORDER BY count(*) DESC, server_url LIMIT 1
"""

_FLAG_SESSIONS_ON_OTHER_SERVERS = text("""
    WITH counted AS (
        SELECT source_name, server_url, count(*) AS sessions FROM handheld_sessions
        WHERE customer_code = :customer_code AND source_name = ANY(:source_names)
          AND server_url IS NOT NULL
        GROUP BY source_name, server_url),
    usual AS (
        SELECT DISTINCT ON (source_name) source_name, server_url FROM counted
        ORDER BY source_name, sessions DESC, server_url),
    marked AS (
        SELECT s.session_id,
               (s.server_url IS NOT NULL AND u.server_url IS NOT NULL
                AND s.server_url <> u.server_url) AS is_on_other_server
        FROM handheld_sessions s LEFT JOIN usual u ON u.source_name = s.source_name
        WHERE s.customer_code = :customer_code AND s.source_name = ANY(:source_names))
    UPDATE handheld_sessions s SET is_on_other_server = marked.is_on_other_server
    FROM marked
    WHERE s.customer_code = :customer_code AND s.session_id = marked.session_id
      AND s.is_on_other_server IS DISTINCT FROM marked.is_on_other_server
""")


async def flag_sessions_on_other_servers(db: AsyncSession, customer_code: str,
                                         source_names: list[str]) -> int:
    """Mark the sessions that point at another server than their source usually shows.

    (source with 3 sessions on wms-test, 1 on wms-live) -> the 1 is marked ; returns how many
    marks changed. Recomputed for the whole source, not added to, so the marks do not depend
    on which file arrived first and a replay leaves them as they are. Only rows whose mark
    changes are written. A tie goes to the server whose address sorts first.
    """
    if not source_names:
        return 0
    result = await db.execute(_FLAG_SESSIONS_ON_OTHER_SERVERS,
                              {"customer_code": customer_code, "source_names": source_names})
    return result.rowcount or 0


async def sources_with_sessions(db: AsyncSession, customer_code: str) -> list[str]:
    """Every source that has a session in this data space."""
    return sorted((await db.execute(
        select(HandheldSession.source_name).where(
            HandheldSession.customer_code == customer_code,
            HandheldSession.source_name.is_not(None)).distinct())).scalars().all())


async def refresh_summaries(db: AsyncSession, customer_code: str,
                            touched: list[HandheldEvent]) -> None:
    """Recompute the sessions the given events belong to, then the handhelds of those sessions.

    Recomputed from what is stored, not added to, so a range read twice or two ranges read in
    the other order leave the same rows.
    """
    session_ids = sorted({event.session_id for event in touched})
    device_names = await refresh_sessions(db, customer_code, session_ids)
    await refresh_devices(db, customer_code, device_names)


#: The WMS servers one source has shown, read from its `session.app_start` events alone. A
#: session says its server once, in that event, so the partial index
#: `ix_handheld_events_app_start_server` (one entry per app start, holding the server) answers
#: this without touching the rest of the event history, however much of it is kept.
SERVERS_OF_SOURCE_SQL = """
    SELECT DISTINCT left(attrs->>'server', 512) AS server_url
    FROM handheld_events
    WHERE customer_code = :customer_code AND source_name = :source_name
      AND event = 'session.app_start' AND left(attrs->>'server', 512) IS NOT NULL
"""

_SERVERS_BY_SOURCE = text("""
    SELECT source_name, left(attrs->>'server', 512) AS server_url, count(DISTINCT session_id)
    FROM handheld_events
    WHERE customer_code = :customer_code AND event = 'session.app_start'
      AND left(attrs->>'server', 512) IS NOT NULL
    GROUP BY source_name, left(attrs->>'server', 512)
""")


async def servers_of_source(db: AsyncSession, customer_code: str, source_name: str) -> list[str]:
    """The distinct WMS servers the sessions of one source pointed at.

    ("tmp-test", "wms-1-handhelds") -> ["http://wms-test:80"]
    """
    rows = await db.execute(text(SERVERS_OF_SOURCE_SQL),
                            {"customer_code": customer_code, "source_name": source_name})
    return sorted(rows.scalars().all())


async def servers_by_source(db: AsyncSession, customer_code: str) -> dict[str, dict[str, int]]:
    """Per source, the WMS servers its sessions pointed at and how many sessions each.

    -> {"wms-1-handhelds": {"http://wms-live:80": 41}}
    This is the check that live and test handhelds do not share a file: a source that reads the
    live machine's folder must show the live server only. A session whose app start line is not
    stored says no server and is not counted here.
    """
    seen: dict[str, dict[str, int]] = {}
    rows = await db.execute(_SERVERS_BY_SOURCE, {"customer_code": customer_code})
    for source, server_url, sessions in rows.all():
        seen.setdefault(source, {})[server_url] = sessions
    return seen


#: Advisory-lock class of "one writer of a data space's handheld telemetry at a time". The
#: two-integer keyspace is shared with the worker singleton (0x7A9B) and the SSH fetch lock
#: (0x55AA); this class is neither, so it can collide with no other lock in the application.
_DATA_SPACE_LOCK_CLASSID = 0x48A1


async def lock_data_space(db: AsyncSession, customer_code: str) -> None:
    """Hold this data space's telemetry until the transaction ends; wait if another holds it.

    Ingestion and retention both change events and then recompute summaries from what they
    see. Run at the same moment, each sees the events without the other's change: ingestion
    still counts the event retention is deleting, retention misses the one ingestion is adding,
    and whichever writes last stores a count that matches no moment. Taking this lock BEFORE
    either changes an event makes them take turns, so each recomputes from the other's
    committed result. Released by commit or rollback; other data spaces are not held up.
    """
    await db.execute(
        text("SELECT pg_advisory_xact_lock(:classid, hashtext(:customer_code))"),
        {"classid": _DATA_SPACE_LOCK_CLASSID, "customer_code": customer_code})


async def flag_conflicting_sessions(db: AsyncSession, customer_code: str,
                                    conflicting: list[HandheldEvent]) -> None:
    """Mark the sessions a look-alike line claimed to belong to."""
    if not conflicting:
        return
    await db.execute(
        update(HandheldSession)
        .where(HandheldSession.customer_code == customer_code,
               HandheldSession.session_id.in_(sorted({e.session_id for e in conflicting})))
        .values(has_conflicting_duplicates=True))
