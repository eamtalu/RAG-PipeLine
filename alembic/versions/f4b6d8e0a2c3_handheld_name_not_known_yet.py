"""Handheld telemetry: a line may come before the app knows the handheld's name.

Revision ID: f4b6d8e0a2c3
Revises: e3a5c7d9f1b2
Create Date: 2026-12-18

The first line of a session is the app start, and on some starts it is written with an empty
`device_name`. Those lines were refused, so the session lost the WMS server it pointed at.
They are events like any other: the key of an event is `(customer_code, session_id, seq)`.

`handheld_events.device_name` and `handheld_sessions.device_name` may now be null. A session
takes its name from its latest line that has one. Dropping NOT NULL changes the catalogue only;
no row is rewritten. `handheld_devices` is unchanged: a handheld always has a name.

The downgrade removes what the old rule could not hold: events without a name, then sessions
without one.
"""

from alembic import op

revision = "f4b6d8e0a2c3"
down_revision = "e3a5c7d9f1b2"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.alter_column("handheld_events", "device_name", nullable=True)
    op.alter_column("handheld_sessions", "device_name", nullable=True)


def downgrade() -> None:
    op.execute("DELETE FROM handheld_events WHERE device_name IS NULL")
    op.execute("DELETE FROM handheld_sessions WHERE device_name IS NULL")
    op.alter_column("handheld_sessions", "device_name", nullable=False)
    op.alter_column("handheld_events", "device_name", nullable=False)
