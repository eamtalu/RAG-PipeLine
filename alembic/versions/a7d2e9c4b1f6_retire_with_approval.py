"""retire "with approval" from the access matrix

Revision ID: a7d2e9c4b1f6
Revises: f6c0e8a2b4d5
Create Date: 2026-12-04

Chunk 277 (owner's decision of 4 Dec 2026): a matrix cell is Allowed or No. Every cell and
per-person override still saying "with_approval" becomes "no", one audit line each
(`app/services/access/authorization/two_state.py`). On tmp-live that is six cells and no override.
A data change only: no column or constraint changes, so the ER diagram's tables stay as they are.

Downgrade changes nothing back: which cells were "with approval" is kept in the audit lines
(detail.reason = "with_approval_removed"), and the code no longer reads that state as a request.
"""

from datetime import datetime, timezone

from alembic import op

from app.services.access.authorization.two_state import retire_with_approval

revision = "a7d2e9c4b1f6"
down_revision = "f6c0e8a2b4d5"
branch_labels = None
depends_on = None


def upgrade() -> None:
    moved = retire_with_approval(op.get_bind(), datetime.now(timezone.utc))
    print(f"chunk 277: with_approval retired: {moved}")


def downgrade() -> None:
    pass
