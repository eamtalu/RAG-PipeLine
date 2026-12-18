"""What every ingestor promises the parse worker, whatever kind of log it reads.

Used by `ingestors.py` (the registry), by each ingestor, and by `workers/log_parse_worker.py`.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Protocol

from app.persistence.models.log_source_object import LogSourceObject
from app.persistence.storage.base import ObjectStorage


@dataclass(frozen=True, slots=True)
class IngestOutcome:
    """What one range produced: how many new rows, and the Job it ran under when the kind has one."""

    rows_inserted: int
    job_id: uuid.UUID | None = None


class SourceObjectIngestor(Protocol):
    """Reads the stored bytes of one queued range and writes that kind's rows."""

    async def ingest(self, obj: LogSourceObject, storage: ObjectStorage) -> IngestOutcome:
        """Store the rows of one range, skipping any it already stored.

        (range of 3 new lines) -> IngestOutcome(3, job) ; (same range again) -> IngestOutcome(0, job)
        """
