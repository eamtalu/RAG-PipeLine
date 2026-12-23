"""dictionary_metrics, dictionary_terms and dictionary_role_grants: the business dictionary's metric
definitions, the words of the published ones, and who may publish them

Revision ID: f7c9e1a3b5d8
Revises: e5a7c9b1d3f6
Create Date: 2026-12-22

Chunk 411 (Gate 2 chunk M, first part, plan C10). A metric definition is versioned and moves
through draft, approved and published; a published version never changes and at most one version
of a metric is published. dictionary_terms keys the published words, so two published metrics
never share one. Publishing needs the Data Publisher role, held as a grant with a scope
("*" or one customer code), never a hard-coded person. Both tables are new and empty, so plain
CREATE INDEX takes no lock anyone waits on.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "f7c9e1a3b5d8"
down_revision = "e5a7c9b1d3f6"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "dictionary_metrics",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("metric_key", sa.String(64), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("name", sa.String(128), nullable=False),
        sa.Column("counts", sa.Text(), nullable=False),
        sa.Column("grain", sa.String(128), nullable=False),
        sa.Column("window_rule", sa.Text(), nullable=False),
        sa.Column("missing_data", sa.Text(), nullable=False),
        sa.Column("unit", sa.String(32), nullable=False),
        sa.Column("builder", sa.String(64), nullable=False),
        sa.Column("output", sa.String(64), nullable=False),
        sa.Column("aliases", postgresql.JSONB(), nullable=False, server_default="[]"),
        sa.Column("created_by", sa.String(128), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("approved_by", sa.String(128), nullable=True),
        sa.Column("approved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("published_by", sa.String(128), nullable=True),
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("retired_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("blocked_by", sa.String(128), nullable=True),
        sa.Column("blocked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("blocked_reason", sa.Text(), nullable=True),
        sa.UniqueConstraint("metric_key", "version", name="uq_dictionary_metrics_key_version"),
    )
    op.create_index("uq_dictionary_metrics_published", "dictionary_metrics", ["metric_key"],
                    unique=True, postgresql_where=sa.text("status = 'published'"))
    op.create_table(
        "dictionary_terms",
        sa.Column("term", sa.String(256), primary_key=True),
        sa.Column("metric_key", sa.String(64), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
    )
    op.create_index("ix_dictionary_terms_metric_key", "dictionary_terms", ["metric_key"])
    op.create_table(
        "dictionary_role_grants",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("principal", sa.String(128), nullable=False),
        sa.Column("role", sa.String(32), nullable=False),
        sa.Column("scope", sa.String(64), nullable=False),
        sa.Column("granted_by", sa.String(128), nullable=False),
        sa.Column("granted_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index("uq_dictionary_role_grants_live", "dictionary_role_grants",
                    ["principal", "role", "scope"], unique=True,
                    postgresql_where=sa.text("revoked_at IS NULL"))


def downgrade() -> None:
    op.drop_index("uq_dictionary_role_grants_live", table_name="dictionary_role_grants")
    op.drop_table("dictionary_role_grants")
    op.drop_index("ix_dictionary_terms_metric_key", table_name="dictionary_terms")
    op.drop_table("dictionary_terms")
    op.drop_index("uq_dictionary_metrics_published", table_name="dictionary_metrics")
    op.drop_table("dictionary_metrics")
