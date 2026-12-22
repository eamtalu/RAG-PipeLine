"""dictionary_sources, dictionary_mappings, dictionary_entities and dictionary_relationships: where
facts come from, which source serves a metric for a customer's sites by explicit precedence, and
the things the business talks about with their typed relationships

Revision ID: a9b1c3d5e7f0
Revises: f7c9e1a3b5d8
Create Date: 2026-12-22

Chunk 412 (Gate 2 chunk M, second part, plan C10). A mapping is versioned like a metric
definition; at most one version per customer, metric and source is published, and the resolver
picks among the published ones by precedence. Both tables are new and empty, so plain CREATE
INDEX takes no lock anyone waits on.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "a9b1c3d5e7f0"
down_revision = "f7c9e1a3b5d8"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "dictionary_sources",
        sa.Column("source_key", sa.String(64), primary_key=True),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("adapter", sa.String(128), nullable=False, unique=True),
        sa.Column("description", sa.Text(), nullable=False),
        sa.Column("created_by", sa.String(128), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_table(
        "dictionary_mappings",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("customer_code", sa.String(64), nullable=False),
        sa.Column("metric_key", sa.String(64), nullable=False),
        sa.Column("metric_version", sa.Integer(), nullable=False),
        sa.Column("source_key", sa.String(64), sa.ForeignKey("dictionary_sources.source_key"),
                  nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("sites", postgresql.JSONB(), nullable=True),
        sa.Column("covers_from", sa.Date(), nullable=True),
        sa.Column("covers_to", sa.Date(), nullable=True),
        sa.Column("precedence", sa.Integer(), nullable=False),
        sa.Column("identity_rule", sa.Text(), nullable=True),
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
        sa.UniqueConstraint("customer_code", "metric_key", "source_key", "version",
                            name="uq_dictionary_mappings_version"),
    )
    op.create_index("uq_dictionary_mappings_published", "dictionary_mappings",
                    ["customer_code", "metric_key", "source_key", "metric_version"], unique=True,
                    postgresql_where=sa.text("status = 'published'"))
    op.create_index("ix_dictionary_mappings_customer_metric", "dictionary_mappings",
                    ["customer_code", "metric_key", "status"])
    op.create_table(
        "dictionary_entities",
        sa.Column("entity_key", sa.String(64), primary_key=True),
        sa.Column("kind", sa.String(32), nullable=False),
        sa.Column("name", sa.String(128), nullable=False),
        sa.Column("aliases", postgresql.JSONB(), nullable=False, server_default="[]"),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("created_by", sa.String(128), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_table(
        "dictionary_relationships",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("subject_kind", sa.String(16), nullable=False),
        sa.Column("subject_key", sa.String(64), nullable=False),
        sa.Column("subject_version", sa.Integer(), nullable=True),
        sa.Column("relation", sa.String(32), nullable=False),
        sa.Column("object_kind", sa.String(16), nullable=False),
        sa.Column("object_key", sa.String(64), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("created_by", sa.String(128), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("subject_kind", "subject_key", "subject_version", "relation",
                            "object_kind", "object_key", name="uq_dictionary_relationships",
                            postgresql_nulls_not_distinct=True),
    )
    op.create_index("ix_dictionary_relationships_subject", "dictionary_relationships",
                    ["subject_kind", "subject_key"])


def downgrade() -> None:
    op.drop_index("ix_dictionary_relationships_subject", table_name="dictionary_relationships")
    op.drop_table("dictionary_relationships")
    op.drop_table("dictionary_entities")
    op.drop_index("ix_dictionary_mappings_customer_metric", table_name="dictionary_mappings")
    op.drop_index("uq_dictionary_mappings_published", table_name="dictionary_mappings")
    op.drop_table("dictionary_mappings")
    op.drop_table("dictionary_sources")
