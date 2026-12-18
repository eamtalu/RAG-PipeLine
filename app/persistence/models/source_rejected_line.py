"""A line of a fetched log that could not be stored as a record, kept so it is never lost.

The downloaded bytes of a range are deleted once the range is ingested, so without this table a
line the parser or the database refused would be gone. Written by the ingestors under
`services/source_ingestion/`, for any kind of log; today the handheld telemetry kind.

One row per distinct refused line and reason: reading the same range again does not add it
again (`uq_source_rejected_lines_line`).
"""

import uuid
from datetime import datetime, timezone

from sqlalchemy import DateTime, Index, Integer, String, Text, UniqueConstraint
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.config.database import Base


class SourceRejectedLine(Base):
    """One refused line: where it was, why, and its text (capped by the parser)."""

    __tablename__ = "source_rejected_lines"
    __table_args__ = (
        UniqueConstraint("customer_code", "log_format", "line_hash", "reason",
                         name="uq_source_rejected_lines_line"),
        Index("ix_source_rejected_lines_customer_created", "customer_code", "created_at"),
        Index("ix_source_rejected_lines_created_at", "created_at"),  # retention
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    customer_code: Mapped[str] = mapped_column(String(64), nullable=False)
    log_format: Mapped[str] = mapped_column(String(32), nullable=False)
    #: sha256 of the line as it was read.
    line_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    reason: Mapped[str] = mapped_column(String(160), nullable=False)
    raw_text: Mapped[str] = mapped_column(Text, nullable=False)
    # --- where it was first seen (soft: must survive the source and the queue row) ---
    source_object_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    source_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    remote_path: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    #: The line's number inside the byte range it arrived in.
    line_number: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), nullable=False)
