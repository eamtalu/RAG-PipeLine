"""The WMS server log (`m3_dotnet`): one queued range into `log_entries`, through Stage 1.

This is the body the parse worker ran for every range before log kinds existed, moved here
unchanged. Used by `ingestors.py`.
"""

from __future__ import annotations

from app.config.database import async_session
from app.persistence.models.job import Job
from app.persistence.models.log_source_object import LogSourceObject
from app.persistence.storage.base import ObjectStorage
from app.services.mnp_log_ingestion.LogIngestion import DOCUMENT_TYPE
from app.services.mnp_log_ingestion.pipeline.parse_insert import run_log_parse_insert
from app.services.source_ingestion.contract import IngestOutcome
from app.services.source_ingestion.handheld_telemetry import parser as telemetry_parser


#: How much of a range the telemetry guard looks at. A telemetry event is a few KiB at most.
_GUARD_PREFIX_BYTES = 64 * 1024


class WrongLogFormat(ValueError):
    """A range queued as the WMS server log holds another kind of log.

    A ValueError on purpose: the shared retry policy treats it as permanent, so the range is
    abandoned at the first attempt with its bytes kept, and nothing reaches `log_entries`.
    """


def _refuse_handheld_telemetry(data: bytes) -> None:
    """Refuse a range whose first line is a handheld telemetry event.

    (range starting with a telemetry event) -> raises ; (range starting with a WMS line) -> None
    The WMS parser folds every line that does not start with a timestamp into the entry above
    it, so telemetry lines would be glued onto a real WMS entry for good. A `{` alone proves
    nothing: a range may begin inside a multi-line WMS entry whose body is JSON. Only a line the
    telemetry parser accepts as an event, with its session, sequence, handheld and time, does.
    """
    # Only a bounded prefix is ever copied: a slice of the first bytes, never a split of the
    # whole range, which would allocate the megabytes after the first newline just to drop them.
    prefix = data[:_GUARD_PREFIX_BYTES].lstrip(b"\xef\xbb\xbf \r\n\t")
    if not prefix.startswith(b"{"):
        return
    line_end = prefix.find(b"\n")
    if line_end == -1 and len(data) > _GUARD_PREFIX_BYTES:
        return  # one line longer than the prefix: no telemetry event is that long
    first_line = prefix if line_end == -1 else prefix[:line_end]
    parsed = telemetry_parser.parse_line(first_line.decode("utf-8", errors="replace").strip(), 1)
    if isinstance(parsed, telemetry_parser.HandheldEvent):
        raise WrongLogFormat(
            "this range starts with a handheld telemetry event, but its source is a WMS server "
            "log source; the telemetry file is in a folder a WMS source reads. Nothing was stored.")


class _RangeAlreadyRead:
    """The storage, answering for one key with bytes that were read a moment ago.

    Stage 1 loads the range itself. The telemetry guard has to see the first line before
    Stage 1 runs, and reading a multi-megabyte range from disk twice for that is a cost every
    WMS range would pay. Everything but that one load goes to the real storage.
    """

    def __init__(self, storage: ObjectStorage, key: str, data: bytes) -> None:
        self._storage, self._key, self._data = storage, key, data

    async def load(self, key: str) -> bytes:
        if key == self._key:
            return self._data
        return await self._storage.load(key)

    def __getattr__(self, name: str):
        return getattr(self._storage, name)


class WmsServerLogIngestor:
    """Parses a range of the WMS server log and inserts its entries, content-deduplicated."""

    async def ingest(self, obj: LogSourceObject, storage: ObjectStorage) -> IngestOutcome:
        """Run Stage 1 on the range's stored bytes under a new Job.

        (range of 3 new lines) -> IngestOutcome(3, job) ; (same range) -> IngestOutcome(0, job)
        """
        # Step 0: Look at the first line before anything is written, because once the WMS parser
        # has glued telemetry lines onto an entry there is no way to take them off again.
        data = await storage.load(obj.storage_key)
        _refuse_handheld_telemetry(data)

        # Step 1: Create the Job for the key that is already on disk, because Stage 1 and every
        # table downstream of it are keyed by a job; going through LogIngestion.ingest instead
        # would save a second copy of the bytes.
        filename = f"{obj.source_name}/{obj.remote_path.rstrip('/').rsplit('/', 1)[-1]}"
        async with async_session() as s:
            job = Job(customer_code=obj.customer_code, filename=filename,
                      storage_key=obj.storage_key, document_type=DOCUMENT_TYPE)
            s.add(job)
            await s.commit()
            job_id = job.id

        # Step 2: Run the unchanged Stage 1 in its own session, so the queue path stores exactly
        # what the inline path and the upload endpoint store for the same bytes.
        async with async_session() as s:
            inserted = await run_log_parse_insert(
                job_id, s, _RangeAlreadyRead(storage, obj.storage_key, data))
        return IngestOutcome(rows_inserted=inserted, job_id=job_id)
