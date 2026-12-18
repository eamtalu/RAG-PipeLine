"""The handheld telemetry log (`handheld_telemetry`): one queued range into its own tables.

The counterpart of `wms_server_log.py` for the second kind of log. Nothing of this kind reaches
`log_entries`, the stitch worker or the analytics fold. Used by `ingestors.py`.
"""

from __future__ import annotations

import asyncio
import logging
from zoneinfo import ZoneInfo

from sqlalchemy import text

from app.config.database import async_session
from app.persistence.models.log_source_object import LogSourceObject
from app.persistence.repositories.customer_repository import get_customer_timezone_raw
from app.persistence.storage.base import ObjectStorage
from app.services.source_ingestion.contract import IngestOutcome
from app.services.source_ingestion.handheld_telemetry import parser, storage
from app.settings import settings

logger = logging.getLogger(__name__)


def _lines_of(range_text: str) -> list[str]:
    """The physical lines of a range, numbered as the parser numbers them (from 1)."""
    return range_text.lstrip("\ufeff").split("\n")


def _refused_lines(range_text: str, parsed: parser.ParsedRange,
                   stored: storage.StoredEvents) -> list[tuple[int, str, str, str]]:
    """Every line of the range that is not an event, as (number, reason, text, hash).

    Three sources: lines the parser could not read, lines that claimed a stored identity with
    other content, and lines the database refused.
    """
    lines = _lines_of(range_text)

    def text_of(line_number: int) -> str:
        return parser.capped_text(lines[line_number - 1].strip())

    refused = [(line.line_number, line.reason, line.raw_text, line.line_hash)
               for line in parsed.rejected]
    refused += [(event.line_number, storage.CONFLICT_REASON, text_of(event.line_number),
                 event.line_hash) for event in stored.conflicting]
    refused += [(event.line_number, reason, text_of(event.line_number), event.line_hash)
                for event, reason in stored.refused]
    return refused


async def _servers_if_a_session_started(db, obj: LogSourceObject,
                                        inserted: list[parser.HandheldEvent]) -> list[str]:
    """The WMS servers this SOURCE has shown so far, looked up only when a session started.

    (range with an app start) -> every server of the source, old ranges included ; (none) -> []
    A session says its server once, in its app start line, so only a range that holds one can
    add a server; every other range skips the lookup. All earlier ranges of the source are
    included, because one range alone usually holds one server even when the file is mixed.
    The lookup reads the app start index only, not the event history.
    """
    if not any(event.event == "session.app_start" for event in inserted):
        return []
    return await storage.servers_of_source(db, obj.customer_code, obj.source_name)


class HandheldTelemetryIngestor:
    """Parses a range of the handheld telemetry log and stores its events once each."""

    async def ingest(self, obj: LogSourceObject, storage_backend: ObjectStorage) -> IngestOutcome:
        """Store the events of one range; a range read again stores nothing new.

        (range of 3 new lines) -> IngestOutcome(3) ; (same range again) -> IngestOutcome(0)
        """
        # Step 1: Read and parse off the event loop, because this worker process also runs
        # the fetcher and the stitcher, and parsing megabytes of JSON would hold all of them.
        data = await storage_backend.load(obj.storage_key)
        range_text = data.decode("utf-8", errors="replace")
        parsed = await asyncio.to_thread(parser.parse_range, range_text)

        async with async_session() as db:
            # Step 2: Give this transaction the ingestion time limit, not the web tier's,
            # otherwise a slow disk would cancel the insert halfway through a batch.
            await db.execute(text(
                f"SET LOCAL statement_timeout = {int(settings.log_worker_statement_timeout_ms)}"))
            raw_zone = await get_customer_timezone_raw(db, obj.customer_code)
            server_zone = ZoneInfo(raw_zone or settings.display_timezone)

            # Step 3: Take this data space's telemetry for the rest of the transaction, before
            # any event changes, otherwise a retention pass running now and this range would
            # each recompute a session from events that lack the other's change.
            await storage.lock_data_space(db, obj.customer_code)

            # Step 4: Store events and refused lines, then the summaries, in ONE transaction,
            # so a failure leaves nothing behind and the retried range starts clean.
            stored = await storage.store_events(db, obj, server_zone, parsed.events)
            refused = _refused_lines(range_text, parsed, stored)
            new_refused = await storage.store_rejected_lines(db, obj, refused)
            await storage.refresh_summaries(db, obj.customer_code, stored.inserted)
            await storage.flag_conflicting_sessions(db, obj.customer_code, stored.conflicting)
            servers = await _servers_if_a_session_started(db, obj, stored.inserted)
            # A session says its server once, when it starts, so only such a range can change
            # which server is usual for the source, or add a session that differs from it.
            if servers and obj.source_name:
                await storage.flag_sessions_on_other_servers(
                    db, obj.customer_code, [obj.source_name])
            await db.commit()

        if len(servers) > 1:
            # One source should show the handhelds of one WMS server: a live file with test
            # sessions in it (or the reverse) would put test activity into the live data space.
            logger.warning(
                "handheld.server_mixed customer=%s source=%s servers=%s - this source has shown "
                "sessions of more than one WMS server; check that live and test handhelds do "
                "not upload into the same file", obj.customer_code, obj.source_name, servers)

        logger.info(
            "handheld.range_stored customer=%s source=%s lines=%d inserted=%d already_stored=%d "
            "conflicting=%d refused_by_database=%d unreadable=%d new_refused_lines=%d",
            obj.customer_code, obj.source_name, len(parsed.events) + len(parsed.rejected),
            len(stored.inserted),
            len(parsed.events) - len(stored.inserted) - len(stored.conflicting)
            - len(stored.refused),
            len(stored.conflicting), len(stored.refused), len(parsed.rejected), new_refused)
        return IngestOutcome(rows_inserted=len(stored.inserted))
