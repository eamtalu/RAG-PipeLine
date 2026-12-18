"""the kind of log a source holds, and the kind of each queued range

Revision ID: e5a7c9b1d3f4
Revises: d4f6a8c0e2b3
Create Date: 2026-12-18

Chunk 361. Until now every SSH source held the WMS server log and the parse worker ran one parser.
`log_ssh_sources.log_format` names the kind of a source and `log_source_objects.log_format` is its
copy on each queued byte range, so the range stays readable after its source is deleted. Both are
NOT NULL with the default `m3_dotnet`: every existing source, every waiting range, and every row
written by code that does not know the column yet is a WMS server-log row. A constant default is
stored in the catalogue, so neither table is rewritten.
"""

import sqlalchemy as sa
from alembic import op

revision = "e5a7c9b1d3f4"
down_revision = "d4f6a8c0e2b3"
branch_labels = None
depends_on = None

_TABLES = ("log_ssh_sources", "log_source_objects")
_WMS_SERVER_LOG = "m3_dotnet"


def upgrade() -> None:
    for table in _TABLES:
        op.add_column(table, sa.Column("log_format", sa.String(32), nullable=False,
                                       server_default=_WMS_SERVER_LOG))


def downgrade() -> None:
    for table in _TABLES:
        op.drop_column(table, "log_format")
