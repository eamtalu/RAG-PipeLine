"""handheld telemetry: the agent reader's row rule, and the index retention deletes by

Revision ID: c1e3a5b7d9f0
Revises: b9d1f3a5c7e8
Create Date: 2026-12-18

Chunk 365. The four tables of chunk 364 join the scoped data registry as "read only by a person
who may see every site", so they get row security and the agent reader's policy like every other
registry table; the reader's select right is granted where the role exists. The tables are empty
(no source can have the telemetry kind until it is switched on), so the locks are free.

`handheld_events` is not partitioned, so its retention is a batched delete by `ingested_at`, the
moment we stored a row; the two indexes are what that delete and the refused-lines delete use.
"""

from alembic import op
from sqlalchemy import text

from app.services.scoped_data import database_lock

revision = "c1e3a5b7d9f0"
down_revision = "b9d1f3a5c7e8"
branch_labels = None
depends_on = None

_TABLES = ("handheld_events", "handheld_sessions", "handheld_devices", "source_rejected_lines")

_APP_START_SERVER_INDEX = """
    CREATE INDEX ix_handheld_events_app_start_server
    ON handheld_events (customer_code, source_name, (left(attrs->>'server', 512)))
    WHERE event = 'session.app_start'
"""


def upgrade() -> None:
    op.create_index("ix_handheld_events_ingested_at", "handheld_events", ["ingested_at"])
    op.create_index("ix_source_rejected_lines_created_at", "source_rejected_lines", ["created_at"])
    # One entry per app start, holding the WMS server the session pointed at: what the check
    # "which servers has this source shown" reads, so it never touches the event history.
    op.execute(_APP_START_SERVER_INDEX)
    for statement in database_lock.policy_statements(_TABLES):
        op.execute(statement)
    has_role = op.get_bind().scalar(text("SELECT 1 FROM pg_roles WHERE rolname = :role"),
                                    {"role": database_lock.ROLE})
    if has_role:
        for table in _TABLES:
            op.execute(f"GRANT SELECT ON {table} TO {database_lock.ROLE}")


def access_removal_statements(*, has_reader_role: bool) -> list[str]:
    """What takes the reader's access to the four tables away again, in the order that is safe.

    The reader's select right goes FIRST. The row rule is what keeps the reader inside one
    customer; taking the rule away while the right is still there would let it read every
    customer's telemetry for as long as the tables exist.
    """
    revokes = [f"REVOKE ALL ON {table} FROM {database_lock.ROLE}" for table in _TABLES]
    return (revokes if has_reader_role else []) + database_lock.removal_statements(_TABLES)


def downgrade() -> None:
    has_role = bool(op.get_bind().scalar(text("SELECT 1 FROM pg_roles WHERE rolname = :role"),
                                         {"role": database_lock.ROLE}))
    for statement in access_removal_statements(has_reader_role=has_role):
        op.execute(statement)
    op.drop_index("ix_handheld_events_app_start_server", table_name="handheld_events")
    op.drop_index("ix_source_rejected_lines_created_at", table_name="source_rejected_lines")
    op.drop_index("ix_handheld_events_ingested_at", table_name="handheld_events")
