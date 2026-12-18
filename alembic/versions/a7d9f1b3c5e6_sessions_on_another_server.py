"""Handheld sessions: the source of a session, and a mark when it points at another server.

Revision ID: a7d9f1b3c5e6
Revises: f4b6d8e0a2c3
Create Date: 2026-12-18

A telemetry line does not say "live" or "test"; its data space is the folder it was fetched
from. A folder can hold a few sessions that point at another WMS server (seen on the dev trial:
5 of 595). `is_on_other_server` marks a session whose server differs from the one most sessions
of the same source point at, so a count can leave it out. `source_name` is what "the same
source" is read from; the index serves "which server does this source usually show".

Sessions stored before this revision get both values here, from their events. Wherever this
runs first the tables are empty, so that step does nothing there.
"""

import sqlalchemy as sa
from alembic import op

revision = "a7d9f1b3c5e6"
down_revision = "f4b6d8e0a2c3"
branch_labels = None
depends_on = None

_SOURCE_OF_EACH_SESSION = """
    UPDATE handheld_sessions s SET source_name = latest.source_name
    FROM (SELECT DISTINCT ON (customer_code, session_id) customer_code, session_id, source_name
          FROM handheld_events WHERE source_name IS NOT NULL
          ORDER BY customer_code, session_id, seq DESC) latest
    WHERE s.customer_code = latest.customer_code AND s.session_id = latest.session_id
"""

_MARK_THE_ODD_ONES = """
    WITH counted AS (
        SELECT customer_code, source_name, server_url, count(*) AS sessions
        FROM handheld_sessions WHERE source_name IS NOT NULL AND server_url IS NOT NULL
        GROUP BY 1, 2, 3),
    usual AS (
        SELECT DISTINCT ON (customer_code, source_name) customer_code, source_name, server_url
        FROM counted ORDER BY customer_code, source_name, sessions DESC, server_url)
    UPDATE handheld_sessions s SET is_on_other_server = true
    FROM usual u
    WHERE s.customer_code = u.customer_code AND s.source_name = u.source_name
      AND s.server_url IS NOT NULL AND s.server_url <> u.server_url
"""


def upgrade() -> None:
    op.add_column("handheld_sessions", sa.Column("source_name", sa.String(255), nullable=True))
    op.add_column("handheld_sessions", sa.Column(
        "is_on_other_server", sa.Boolean(), nullable=False, server_default="false"))
    op.execute(_SOURCE_OF_EACH_SESSION)
    op.create_index("ix_handheld_sessions_customer_source", "handheld_sessions",
                    ["customer_code", "source_name", "server_url"])
    op.execute(_MARK_THE_ODD_ONES)


def downgrade() -> None:
    op.drop_index("ix_handheld_sessions_customer_source", table_name="handheld_sessions")
    op.drop_column("handheld_sessions", "is_on_other_server")
    op.drop_column("handheld_sessions", "source_name")
