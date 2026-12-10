"""end the approved access requests of people deleted before chunk 328

Revision ID: de460fa145ad
Revises: b1d3f5a7c9e2
Create Date: 2026-12-10

Chunk 328. Deleting a person withdrew only pending requests, so an approved access request stayed
`approved` with no user behind it, and the Teams page of that person waited on "Loading your
access..." for ever. Deletion now ends such a request itself; this repairs the ones left before.
Data only, no schema change. The rows it ends carry `decided_by = REPAIRED_BY`, so the downgrade
puts exactly those back.
"""

import sqlalchemy as sa
from alembic import op

revision = "de460fa145ad"
down_revision = "b1d3f5a7c9e2"
branch_labels = None
depends_on = None

#: who the repaired rows name as having ended them
REPAIRED_BY = "system:chunk328-repair"


def end_orphaned_approved_requests(connection) -> int:
    """End every approved access request whose person has no user row; how many were ended.

    (USR-1 approved, its person deleted) -> 1, USR-1 ended ; (approved, person present) -> 0
    """
    result = connection.execute(sa.text("""
        UPDATE access_approvals a
           SET status = 'ended', decided_by = :by, decided_at = now()
         WHERE a.kind = 'access_request' AND a.status = 'approved'
           AND NOT EXISTS (SELECT 1 FROM teams_users u
                            WHERE u.customer_code = a.customer_code
                              AND u.object_id = a.requested_by)
    """), {"by": REPAIRED_BY})
    return result.rowcount or 0


def upgrade() -> None:
    end_orphaned_approved_requests(op.get_bind())


def downgrade() -> None:
    op.get_bind().execute(sa.text(
        "UPDATE access_approvals SET status = 'approved' WHERE status = 'ended' AND decided_by = :by"
    ), {"by": REPAIRED_BY})
