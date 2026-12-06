"""who is looking at test data, when a test company was last looked at, and test answers

Revision ID: b4d6f8a0c2e5
Revises: a2c8e0f4b6d9
Create Date: 2026-12-05

Step 90 (eSmart Eye v2 Test mode).
- `teams_test_modes`: one row per person of a live space while they look at its linked test space,
  with the company; it stays until they go back to live. A new, empty table.
- `tenant_companies.last_tested_at`: when someone last chose that test company, for "Last used".
- `teams_conversation_turns.test_label`: "Test · 940" on an answer read from test data, so the
  history says so and the agent's memory never mixes test and live turns.
All additive; NULL means live, as every existing row is.
"""

import sqlalchemy as sa
from alembic import op

revision = "b4d6f8a0c2e5"
down_revision = "a2c8e0f4b6d9"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "teams_test_modes",
        sa.Column("customer_code", sa.String(64),
                  sa.ForeignKey("customers.customer_code", ondelete="CASCADE"), primary_key=True),
        sa.Column("user_object_id", sa.String(128), primary_key=True),
        sa.Column("test_space", sa.String(64),
                  sa.ForeignKey("customers.customer_code", ondelete="CASCADE"), nullable=False),
        sa.Column("company", sa.String(16), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.add_column("tenant_companies", sa.Column("last_tested_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("teams_conversation_turns", sa.Column("test_label", sa.String(40), nullable=True))


def downgrade() -> None:
    op.drop_column("teams_conversation_turns", "test_label")
    op.drop_column("tenant_companies", "last_tested_at")
    op.drop_table("teams_test_modes")
