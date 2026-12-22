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
#   dictionary_role_grants holds who may publish: the Data Publisher role as a grant with a
#   scope ("*" for shared definitions, or one customer code), never a hard-coded person (owner,
#   22 Dec 2026, Q2 a). A revoked grant keeps its row, with revoked_at, for the audit trail.

import uuid
from datetime import datetime

from sqlalchemy import DateTime, Index, Integer, String, Text, UniqueConstraint, text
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
