"""handheld telemetry: events, sessions, devices, and the lines no kind could store

Revision ID: b9d1f3a5c7e8
Revises: f6b8d0c2e4a5
Create Date: 2026-12-18

Chunk 364. Four new tables and nothing changed on an existing one.

- `handheld_events`: one line of the handheld telemetry log. Plain, not partitioned: its natural
  key is `(customer_code, session_id, seq)`, and the only time a line carries is the handheld's
  own clock, which cannot be trusted to say which day a row belongs to.
- `handheld_sessions`, `handheld_devices`: summaries recomputed from the events.
- `source_rejected_lines`: a refused line of any log kind, kept because the downloaded bytes
  are deleted once a range is ingested.

No source can have the telemetry kind yet, so the tables stay empty until it is enabled.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "b9d1f3a5c7e8"
down_revision = "f6b8d0c2e4a5"
branch_labels = None
depends_on = None

_TIME = sa.DateTime(timezone=True)


def _uuid() -> postgresql.UUID:
    return postgresql.UUID(as_uuid=True)


def upgrade() -> None:
    op.create_table(
        "handheld_events",
        sa.Column("id", _uuid(), primary_key=True),
        sa.Column("customer_code", sa.String(64), nullable=False),
        sa.Column("session_id", sa.String(64), nullable=False),
        sa.Column("seq", sa.BigInteger, nullable=False),
        sa.Column("line_hash", sa.String(64), nullable=False),
        sa.Column("device_at", _TIME, nullable=False),
        sa.Column("server_at", _TIME, nullable=True),
        sa.Column("level", sa.String(16), nullable=True),
        sa.Column("event", sa.String(64), nullable=False),
        sa.Column("event_raw", sa.String(256), nullable=False),
        sa.Column("device_name", sa.String(64), nullable=False),
        sa.Column("device_number", sa.Integer, nullable=True),
        sa.Column("user_name", sa.String(64), nullable=True),
        sa.Column("warehouse", sa.String(16), nullable=True),
        sa.Column("company", sa.String(16), nullable=True),
        sa.Column("transaction_name", sa.String(128), nullable=True),
        sa.Column("app_version", sa.String(32), nullable=True),
        sa.Column("req_id", sa.String(128), nullable=True),
        sa.Column("http_method", sa.String(8), nullable=True),
        sa.Column("path", sa.String(512), nullable=True),
        sa.Column("api_method", sa.String(128), nullable=True),
        sa.Column("status", sa.Integer, nullable=True),
        sa.Column("total_ms", sa.Integer, nullable=True),
        sa.Column("ttfb_ms", sa.Integer, nullable=True),
        sa.Column("dns_ms", sa.Integer, nullable=True),
        sa.Column("connect_ms", sa.Integer, nullable=True),
        sa.Column("req_bytes", sa.Integer, nullable=True),
        sa.Column("resp_bytes", sa.Integer, nullable=True),
        sa.Column("is_conn_reused", sa.Boolean, nullable=True),
        sa.Column("failure", sa.String(64), nullable=True),
        sa.Column("exception", sa.String(256), nullable=True),
        sa.Column("api_error_code", sa.String(32), nullable=True),
        sa.Column("attrs", postgresql.JSONB, nullable=False, server_default="{}"),
        sa.Column("source_object_id", _uuid(), nullable=True),
        sa.Column("source_name", sa.String(255), nullable=True),
        sa.Column("line_number", sa.Integer, nullable=True),
        sa.Column("ingested_at", _TIME, nullable=False),
        sa.UniqueConstraint("customer_code", "session_id", "seq",
                            name="uq_handheld_events_identity"),
    )
    op.create_index("ix_handheld_events_customer_device_at", "handheld_events",
                    ["customer_code", "device_at"])
    op.create_index("ix_handheld_events_customer_device", "handheld_events",
                    ["customer_code", "device_name", "device_at"])
    op.create_index("ix_handheld_events_customer_req_id", "handheld_events",
                    ["customer_code", "req_id"], postgresql_where=sa.text("req_id IS NOT NULL"))

    op.create_table(
        "handheld_sessions",
        sa.Column("customer_code", sa.String(64), primary_key=True),
        sa.Column("session_id", sa.String(64), primary_key=True),
        sa.Column("device_name", sa.String(64), nullable=False),
        sa.Column("device_number", sa.Integer, nullable=True),
        sa.Column("user_name", sa.String(64), nullable=True),
        sa.Column("warehouse", sa.String(16), nullable=True),
        sa.Column("app_version", sa.String(32), nullable=True),
        sa.Column("server_url", sa.String(512), nullable=True),
        sa.Column("manufacturer", sa.String(64), nullable=True),
        sa.Column("model", sa.String(64), nullable=True),
        sa.Column("os_sdk", sa.String(16), nullable=True),
        sa.Column("build", sa.String(32), nullable=True),
        sa.Column("first_event_at", _TIME, nullable=False),
        sa.Column("last_event_at", _TIME, nullable=False),
        sa.Column("event_count", sa.Integer, nullable=False),
        sa.Column("has_conflicting_duplicates", sa.Boolean, nullable=False,
                  server_default="false"),
        sa.Column("updated_at", _TIME, nullable=False),
    )
    op.create_index("ix_handheld_sessions_customer_device", "handheld_sessions",
                    ["customer_code", "device_name"])

    op.create_table(
        "handheld_devices",
        sa.Column("customer_code", sa.String(64), primary_key=True),
        sa.Column("device_name", sa.String(64), primary_key=True),
        sa.Column("device_number", sa.Integer, nullable=True),
        sa.Column("manufacturer", sa.String(64), nullable=True),
        sa.Column("model", sa.String(64), nullable=True),
        sa.Column("app_version", sa.String(32), nullable=True),
        sa.Column("last_user_name", sa.String(64), nullable=True),
        sa.Column("last_warehouse", sa.String(16), nullable=True),
        sa.Column("session_count", sa.Integer, nullable=False),
        sa.Column("first_seen_at", _TIME, nullable=False),
        sa.Column("last_seen_at", _TIME, nullable=False),
        sa.Column("updated_at", _TIME, nullable=False),
    )

    op.create_table(
        "source_rejected_lines",
        sa.Column("id", _uuid(), primary_key=True),
        sa.Column("customer_code", sa.String(64), nullable=False),
        sa.Column("log_format", sa.String(32), nullable=False),
        sa.Column("line_hash", sa.String(64), nullable=False),
        sa.Column("reason", sa.String(160), nullable=False),
        sa.Column("raw_text", sa.Text, nullable=False),
        sa.Column("source_object_id", _uuid(), nullable=True),
        sa.Column("source_name", sa.String(255), nullable=True),
        sa.Column("remote_path", sa.String(1024), nullable=True),
        sa.Column("line_number", sa.Integer, nullable=True),
        sa.Column("created_at", _TIME, nullable=False),
        sa.UniqueConstraint("customer_code", "log_format", "line_hash", "reason",
                            name="uq_source_rejected_lines_line"),
    )
    op.create_index("ix_source_rejected_lines_customer_created", "source_rejected_lines",
                    ["customer_code", "created_at"])


def downgrade() -> None:
    for table in ("source_rejected_lines", "handheld_devices", "handheld_sessions",
                  "handheld_events"):
        op.drop_table(table)
