"""a content check of the bytes a file checkpoint has passed

Revision ID: f6b8d0c2e4a5
Revises: e5a7c9b1d3f4
Create Date: 2026-12-18

Chunk 363. `log_ssh_file_checkpoints.consumed_checksum` is crc32 + adler32 of every byte of the
file before `last_offset`. A checkpoint belongs to a path and rotation renames files, so a
renamed file that also grew is recognised by content: the head fingerprint covers only the first
few KiB, and two logs can share those and differ afterwards. Written only for a kind whose
records must stay whole; NULL everywhere else, including every existing row. Nullable with no
default, so the table is not rewritten.
"""

import sqlalchemy as sa
from alembic import op

revision = "f6b8d0c2e4a5"
down_revision = "e5a7c9b1d3f4"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("log_ssh_file_checkpoints",
                  sa.Column("consumed_checksum", sa.String(16), nullable=True))


def downgrade() -> None:
    op.drop_column("log_ssh_file_checkpoints", "consumed_checksum")
