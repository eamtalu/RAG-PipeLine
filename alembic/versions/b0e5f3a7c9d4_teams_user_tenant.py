"""the Entra directory a person uses the app from

Revision ID: b0e5f3a7c9d4
Revises: a9d4e2f6b8c3
Create Date: 2026-11-28

Chunk 253 (program step 3, slice 4a). A customer can have several Entra directories bound, and
Microsoft finds a person only through their own. The Teams bell used the first one bound, which
on the first live try was a directory without Teams. teams_users.tenant_id is learned when the
person uses the app.
"""

import sqlalchemy as sa
from alembic import op

revision = "b0e5f3a7c9d4"
down_revision = "a9d4e2f6b8c3"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("teams_users", sa.Column("tenant_id", sa.String(64), nullable=True))


def downgrade() -> None:
    op.drop_column("teams_users", "tenant_id")
