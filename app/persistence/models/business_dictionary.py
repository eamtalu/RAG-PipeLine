# business_dictionary.py - the business dictionary's metric definitions and its publisher grants
#
#   Gate 2 chunk M (plan C10), first part. A metric definition says what is counted, at what
#   grain, over which window, how missing data is handled, which fixed-rule builder computes it
#   and which of its outputs is the figure; `aliases` are the words people use for it. Versions
#   of one metric_key move through draft -> approved -> published; a published version is never
#   changed, a newer published version retires it, and any version can be blocked. At most one
#   version of a key is published (partial unique index).
#
#   Metric definitions are shared by every customer, so the table has no customer_code; a
#   customer-specific mapping comes with sources (a later part of chunk M).
#
#   dictionary_terms holds the words of the published versions, one row per normalised word with
#   the word as its primary key, so two published metrics can never answer to one word, even when
#   two publications race (review of chunk 411). Publishing writes the version's words in the
#   same transaction; retiring or blocking it removes them.
#
#   dictionary_sources and dictionary_mappings (chunk 412): where facts can come from, and one
#   customer's binding of a published metric to a source for some or all of its sites, over a
#   covered period, with an explicit precedence; the resolver picks one (plan C10, owner Q3 a).
#
#   dictionary_role_grants holds who may publish: the Data Publisher role as a grant with a
#   scope ("*" for shared definitions, or one customer code), never a hard-coded person (owner,
#   22 Dec 2026, Q2 a). A revoked grant keeps its row, with revoked_at, for the audit trail.

import uuid
from datetime import date, datetime

from sqlalchemy import (
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.config.database import Base


class DictionaryMetric(Base):
    __tablename__ = "dictionary_metrics"
    __table_args__ = (
        UniqueConstraint("metric_key", "version", name="uq_dictionary_metrics_key_version"),
        # one served version per metric
        Index("uq_dictionary_metrics_published", "metric_key", unique=True,
              postgresql_where=text("status = 'published'")),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    metric_key: Mapped[str] = mapped_column(String(64), nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    # draft | approved | published | retired | blocked
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    counts: Mapped[str] = mapped_column(Text, nullable=False)
    grain: Mapped[str] = mapped_column(String(128), nullable=False)
    window_rule: Mapped[str] = mapped_column(Text, nullable=False)
    missing_data: Mapped[str] = mapped_column(Text, nullable=False)
    unit: Mapped[str] = mapped_column(String(32), nullable=False)
    # the fixed-rule builder that computes it (app/services/report_builders BUILDERS) and its field
    builder: Mapped[str] = mapped_column(String(64), nullable=False)
    output: Mapped[str] = mapped_column(String(64), nullable=False)
    # the words people use for it, as written; matched by their plain words (lower, no hyphens)
    aliases: Mapped[list] = mapped_column(JSONB, nullable=False, server_default="[]")
    created_by: Mapped[str] = mapped_column(String(128), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    approved_by: Mapped[str | None] = mapped_column(String(128), nullable=True)
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    published_by: Mapped[str | None] = mapped_column(String(128), nullable=True)
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    retired_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    blocked_by: Mapped[str | None] = mapped_column(String(128), nullable=True)
    blocked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    blocked_reason: Mapped[str | None] = mapped_column(Text, nullable=True)


class DictionaryTerm(Base):
    __tablename__ = "dictionary_terms"

    # the normalised word: lower case, hyphens and underscores as spaces, single spaces
    term: Mapped[str] = mapped_column(String(256), primary_key=True)
    metric_key: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False)


class DictionaryRoleGrant(Base):
    __tablename__ = "dictionary_role_grants"
    __table_args__ = (
        # one live grant of a role per person and scope
        Index("uq_dictionary_role_grants_live", "principal", "role", "scope", unique=True,
              postgresql_where=text("revoked_at IS NULL")),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    # the person's Entra object id, as the access records name them
    principal: Mapped[str] = mapped_column(String(128), nullable=False)
    # data_publisher
    role: Mapped[str] = mapped_column(String(32), nullable=False)
    # "*" for shared definitions, or one customer code
    scope: Mapped[str] = mapped_column(String(64), nullable=False)
    granted_by: Mapped[str] = mapped_column(String(128), nullable=False)
    granted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class DictionarySource(Base):
    """Where facts can come from: a fixed-rule builder, an approved view or a read-only API.

    The adapter names the code that reaches it ("report_builder:fill_rate", "mock_api:fill_rate");
    credentials, endpoints and accounts stay server-side in the adapter, never here (plan C10).
    """

    __tablename__ = "dictionary_sources"

    source_key: Mapped[str] = mapped_column(String(64), primary_key=True)
    # builder | database | api
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    # one source per adapter: two source records on one adapter would be one read, two labels
    adapter: Mapped[str] = mapped_column(String(128), nullable=False, unique=True)
    description: Mapped[str] = mapped_column(Text, nullable=False)
    created_by: Mapped[str] = mapped_column(String(128), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class DictionaryMapping(Base):
    """One customer's binding of a published metric to a source, for some or all of its sites,
    over a covered period, with an explicit precedence; versioned like a metric definition."""

    __tablename__ = "dictionary_mappings"
    __table_args__ = (
        UniqueConstraint("customer_code", "metric_key", "source_key", "version",
                         name="uq_dictionary_mappings_version"),
        # one served version per customer, metric, source and metric version, so a mapping for the
        # next metric version can be staged while the current one still serves
        Index("uq_dictionary_mappings_published", "customer_code", "metric_key", "source_key",
              "metric_version", unique=True, postgresql_where=text("status = 'published'")),
        # "this customer's published mappings of a metric", the resolver's read
        Index("ix_dictionary_mappings_customer_metric", "customer_code", "metric_key", "status"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    customer_code: Mapped[str] = mapped_column(String(64), nullable=False)
    metric_key: Mapped[str] = mapped_column(String(64), nullable=False)
    # the metric version the mapping was approved for; a new metric version needs a new mapping
    metric_version: Mapped[int] = mapped_column(Integer, nullable=False)
    source_key: Mapped[str] = mapped_column(
        String(64), ForeignKey("dictionary_sources.source_key"), nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    # draft | approved | published | retired | blocked
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    # the sites it covers; NULL covers every site of the customer
    # none_as_null: "every site" is SQL NULL, never the JSON value null, so the resolver's
    # "sites IS NULL" finds it
    sites: Mapped[list | None] = mapped_column(JSONB(none_as_null=True), nullable=True)
    covers_from: Mapped[date | None] = mapped_column(Date, nullable=True)
    covers_to: Mapped[date | None] = mapped_column(Date, nullable=True)
    # lower wins; two covering mappings with equal precedence are refused, never guessed
    precedence: Mapped[int] = mapped_column(Integer, nullable=False)
    # how the same record is recognised in two sources; NULL means never combined (owner Q3 a)
    identity_rule: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_by: Mapped[str] = mapped_column(String(128), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    approved_by: Mapped[str | None] = mapped_column(String(128), nullable=True)
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    published_by: Mapped[str | None] = mapped_column(String(128), nullable=True)
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    retired_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    blocked_by: Mapped[str | None] = mapped_column(String(128), nullable=True)
    blocked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    blocked_reason: Mapped[str | None] = mapped_column(Text, nullable=True)


class DictionaryEntity(Base):
    """A thing the business talks about: a site, a pick line, an item, a route, a handheld."""

    __tablename__ = "dictionary_entities"

    entity_key: Mapped[str] = mapped_column(String(64), primary_key=True)
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    aliases: Mapped[list] = mapped_column(JSONB, nullable=False, server_default="[]")
    # published | blocked
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    created_by: Mapped[str] = mapped_column(String(128), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class DictionaryRelationship(Base):
    """A typed relationship: fill rate counts pick lines; a pick line belongs to an item."""

    __tablename__ = "dictionary_relationships"
    __table_args__ = (
        UniqueConstraint("subject_kind", "subject_key", "subject_version", "relation",
                         "object_kind", "object_key", name="uq_dictionary_relationships",
                         postgresql_nulls_not_distinct=True),
        Index("ix_dictionary_relationships_subject", "subject_kind", "subject_key"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    # metric | entity
    subject_kind: Mapped[str] = mapped_column(String(16), nullable=False)
    subject_key: Mapped[str] = mapped_column(String(64), nullable=False)
    # the metric version the relationship was checked against; NULL for an entity subject. It is
    # served only while that version is the published one (second review of step M).
    subject_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # counts | measured_per | belongs_to
    relation: Mapped[str] = mapped_column(String(32), nullable=False)
    object_kind: Mapped[str] = mapped_column(String(16), nullable=False)
    object_key: Mapped[str] = mapped_column(String(64), nullable=False)
    # published | blocked
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    created_by: Mapped[str] = mapped_column(String(128), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
