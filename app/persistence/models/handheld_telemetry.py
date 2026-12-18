"""What the handheld telemetry log is stored as: events, and two summaries derived from them.

The handheld app writes one JSON line per event (a network call, a crash, a sign-in). The
telemetry ingestor (`services/source_ingestion/handheld_telemetry/ingestor.py`) stores each line
as one `handheld_events` row and keeps `handheld_sessions` and `handheld_devices` in step.

- An event IS `(customer_code, session_id, seq)`: the app numbers the lines of one run of
  itself, so that triple is unique, and a line read twice is one row.
- Sessions and devices hold nothing of their own: every value is recomputed from the events
  (sessions) or from the sessions (devices), so reading a file again, or its parts in another
  order, always ends in the same rows.
- `customer_code` is the data space the file was fetched through, a soft key as on every log
  table. A handheld is not tied to a company or a site: `warehouse` is a value of each event,
  as the line states it, and `company` stays empty until it is filled from the WMS's own record
  of the same call.
- `device_at` is the handheld's own clock, which is known to run ahead; `server_at` is the WMS
  server's clock from the reply, where there was one.
"""

import uuid
from datetime import datetime, timezone

from sqlalchemy import (
    BigInteger, Boolean, DateTime, Index, Integer, String, UniqueConstraint, text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.config.database import Base


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


class HandheldEvent(Base):
    """One line of the handheld telemetry log."""

    __tablename__ = "handheld_events"
    __table_args__ = (
        UniqueConstraint("customer_code", "session_id", "seq", name="uq_handheld_events_identity"),
        # reads by time, and the retention delete
        Index("ix_handheld_events_customer_device_at", "customer_code", "device_at"),
        # one handheld's history
        Index("ix_handheld_events_customer_device", "customer_code", "device_name", "device_at"),
        # one person's events by time: with date, the first search the owner named
        Index("ix_handheld_events_customer_user", "customer_code", "user_name", "device_at",
              postgresql_where=text("user_name IS NOT NULL")),
        # retention deletes by when WE stored the row, never by the handheld's clock
        Index("ix_handheld_events_ingested_at", "ingested_at"),
        # one entry per app start, with the WMS server the session pointed at: answers "which
        # servers has this source shown" without reading the event history
        Index("ix_handheld_events_app_start_server", "customer_code", "source_name",
              text("left(attrs->>'server', 512)"),
              postgresql_where=text("event = 'session.app_start'")),
        # the join to the WMS's record of the same call
        Index("ix_handheld_events_customer_req_id", "customer_code", "req_id",
              postgresql_where=text("req_id IS NOT NULL")),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    customer_code: Mapped[str] = mapped_column(String(64), nullable=False)

    # --- identity, exactly as the handheld sent it ---
    session_id: Mapped[str] = mapped_column(String(64), nullable=False)
    seq: Mapped[int] = mapped_column(BigInteger, nullable=False)
    #: sha256 of the line. A second arrival of the same identity with another hash is another
    #: line claiming to be this event; it is kept in `source_rejected_lines`, never stored here.
    line_hash: Mapped[str] = mapped_column(String(64), nullable=False)

    # --- when ---
    device_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    server_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    # --- what ---
    level: Mapped[str | None] = mapped_column(String(16), nullable=True)
    event: Mapped[str] = mapped_column(String(64), nullable=False)       # area.action
    event_raw: Mapped[str] = mapped_column(String(256), nullable=False)  # the name as sent

    # --- who and where ---
    #: The serial. Null on a line written before the app knew its own name.
    device_name: Mapped[str | None] = mapped_column(String(64), nullable=True)
    device_number: Mapped[int | None] = mapped_column(Integer, nullable=True)
    user_name: Mapped[str | None] = mapped_column(String(64), nullable=True)
    warehouse: Mapped[str | None] = mapped_column(String(16), nullable=True)
    #: Not in the line. Empty until it is filled from the WMS call with the same request id.
    company: Mapped[str | None] = mapped_column(String(16), nullable=True)
    transaction_name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    app_version: Mapped[str | None] = mapped_column(String(32), nullable=True)

    # --- a network call (empty for other events) ---
    req_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    http_method: Mapped[str | None] = mapped_column(String(8), nullable=True)
    path: Mapped[str | None] = mapped_column(String(512), nullable=True)
    api_method: Mapped[str | None] = mapped_column(String(128), nullable=True)
    status: Mapped[int | None] = mapped_column(Integer, nullable=True)
    total_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    ttfb_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    dns_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    connect_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    req_bytes: Mapped[int | None] = mapped_column(Integer, nullable=True)
    resp_bytes: Mapped[int | None] = mapped_column(Integer, nullable=True)
    is_conn_reused: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    failure: Mapped[str | None] = mapped_column(String(64), nullable=True)
    exception: Mapped[str | None] = mapped_column(String(256), nullable=True)
    api_error_code: Mapped[str | None] = mapped_column(String(32), nullable=True)

    #: Everything the event carried, whole.
    attrs: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict, server_default="{}")

    # --- where the line came from (soft: must survive the source and the queue row) ---
    source_object_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    source_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    #: The line's number inside the byte range it arrived in, not inside the file.
    line_number: Mapped[int | None] = mapped_column(Integer, nullable=True)
    ingested_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utc_now,
                                                  nullable=False)


class HandheldSession(Base):
    """One run of the app on one handheld: a summary recomputed from its events."""

    __tablename__ = "handheld_sessions"
    __table_args__ = (
        Index("ix_handheld_sessions_customer_device", "customer_code", "device_name"),
        # the sessions of one source with their server: finds the server a source usually shows
        Index("ix_handheld_sessions_customer_source", "customer_code", "source_name",
              "server_url"),
    )

    customer_code: Mapped[str] = mapped_column(String(64), primary_key=True)
    session_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    #: From the session's latest line that names a handheld; null while none does.
    device_name: Mapped[str | None] = mapped_column(String(64), nullable=True)
    device_number: Mapped[int | None] = mapped_column(Integer, nullable=True)
    #: The latest person and warehouse the session named, by line order.
    user_name: Mapped[str | None] = mapped_column(String(64), nullable=True)
    warehouse: Mapped[str | None] = mapped_column(String(16), nullable=True)
    app_version: Mapped[str | None] = mapped_column(String(32), nullable=True)
    # --- from the session's `session.app_start` event, when it was seen ---
    #: The WMS server the handheld pointed at: what tells a live session from a test one.
    server_url: Mapped[str | None] = mapped_column(String(512), nullable=True)
    manufacturer: Mapped[str | None] = mapped_column(String(64), nullable=True)
    model: Mapped[str | None] = mapped_column(String(64), nullable=True)
    os_sdk: Mapped[str | None] = mapped_column(String(16), nullable=True)
    build: Mapped[str | None] = mapped_column(String(32), nullable=True)
    # --- over all its events ---
    first_event_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_event_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    event_count: Mapped[int] = mapped_column(Integer, nullable=False)
    #: The source (the folder of one machine) the session's latest line was fetched through.
    source_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    #: The session points at another WMS server than most sessions of its source. A line does
    #: not say "live" or "test"; the data space is the folder's, so a few sessions of another
    #: environment can sit in a folder. Marked, never moved: a count can leave them out.
    is_on_other_server: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false")
    #: A line arrived that claimed an identity of this session with other content.
    has_conflicting_duplicates: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false")
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utc_now,
                                                 nullable=False)


class HandheldDevice(Base):
    """One handheld in one data space: a summary recomputed from its sessions."""

    __tablename__ = "handheld_devices"

    customer_code: Mapped[str] = mapped_column(String(64), primary_key=True)
    device_name: Mapped[str] = mapped_column(String(64), primary_key=True)
    # --- from its latest session ---
    device_number: Mapped[int | None] = mapped_column(Integer, nullable=True)
    manufacturer: Mapped[str | None] = mapped_column(String(64), nullable=True)
    model: Mapped[str | None] = mapped_column(String(64), nullable=True)
    app_version: Mapped[str | None] = mapped_column(String(32), nullable=True)
    last_user_name: Mapped[str | None] = mapped_column(String(64), nullable=True)
    last_warehouse: Mapped[str | None] = mapped_column(String(16), nullable=True)
    # --- over all its sessions ---
    session_count: Mapped[int] = mapped_column(Integer, nullable=False)
    first_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utc_now,
                                                 nullable=False)
