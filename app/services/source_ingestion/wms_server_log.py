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


class WmsServerLogIngestor:
    """Parses a range of the WMS server log and inserts its entries, content-deduplicated."""

    async def ingest(self, obj: LogSourceObject, storage: ObjectStorage) -> IngestOutcome:
        """Run Stage 1 on the range's stored bytes under a new Job.

        (range of 3 new lines) -> IngestOutcome(3, job) ; (same range again) -> IngestOutcome(0, job)
        """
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
            inserted = await run_log_parse_insert(job_id, s, storage)
        return IngestOutcome(rows_inserted=inserted, job_id=job_id)
