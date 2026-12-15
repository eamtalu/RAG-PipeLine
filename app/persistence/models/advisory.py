# advisory.py — what the agents of the eSmart Eye Teams app found (stage D, step 9)
#
#   An advisory is one thing worth a person's attention: a delivery likely to leave lines behind,
#   a stock count that disagrees with the system, a location that keeps turning up empty. An agent
#   runs on its own cadence, writes its findings here (one row per thing, by dedup_key, kept open
#   while the finding persists and resolved when it clears), and the people act on them:
#   acknowledge, assign, snooze, dismiss. advisory_agents is each agent's switch and cadence per
#   customer; advisory_agent_runs the ledger of every run.
#
#   customer_code is a real foreign key, as on the access tables.

import uuid
from datetime import datetime, timezone
from decimal import Decimal

from sqlalchemy import (Boolean, DateTime, Float, ForeignKey, Index, Integer, Numeric, String, Text,
                        UniqueConstraint)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.config.database import Base

SEVERITIES = ("high", "medium", "low")
ADVISORY_STATUSES = ("open", "acknowledged", "snoozed", "resolved", "dismissed")
AGENT_NAMES = ("delivery", "stock", "location", "forecast", "shortage", "data_quality", "access_watch")


def _now() -> datetime:
    return datetime.now(timezone.utc)


class Advisory(Base):
    __tablename__ = "advisories"
    __table_args__ = (
        # One row per company and finding (chunk 290): two companies of a data space can share an
        # item, a location and a delivery number. NULLS NOT DISTINCT keeps rows without a company
        # unique among themselves.
        UniqueConstraint("customer_code", "company", "dedup_key", name="uq_advisories_dedup",
                         postgresql_nulls_not_distinct=True),
        Index("ix_advisories_customer_status", "customer_code", "status", "opened_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    customer_code: Mapped[str] = mapped_column(
        String(64), ForeignKey("customers.customer_code", ondelete="CASCADE"), nullable=False)
    site_id: Mapped[str | None] = mapped_column(String(16), nullable=True)
    #: The WMS company (M3 CONO) of the row the agent read (chunk 231). `site_id` holds that
    #: row's warehouse, so the two together name the place the advisory is about.
    company: Mapped[str | None] = mapped_column(String(16), nullable=True)
    agent: Mapped[str] = mapped_column(String(32), nullable=False)
    severity: Mapped[str] = mapped_column(String(8), nullable=False)
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    evidence: Mapped[str | None] = mapped_column(Text, nullable=True)
    impact: Mapped[str | None] = mapped_column(Text, nullable=True)
    recommended: Mapped[str | None] = mapped_column(Text, nullable=True)
    confidence: Mapped[float | None] = mapped_column(Float, nullable=True)  # 0..1 where the agent has one
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="open", server_default="open")
    assignee_object_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    assignee_name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    acknowledged_by: Mapped[str | None] = mapped_column(String(128), nullable=True)
    snoozed_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    due_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    dedup_key: Mapped[str] = mapped_column(String(200), nullable=False)
    source: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)  # what it points at
    # step 17: the kind of finding (kinds.py) and what it is about, in words, for the tab's groups
    kind: Mapped[str] = mapped_column(String(32), nullable=False, default="other", server_default="other")
    about: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict, server_default="{}")
    actions: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)  # the buttons it offers
    opened_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, onupdate=_now, nullable=False)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, nullable=False)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    resolved_reason: Mapped[str | None] = mapped_column(String(64), nullable=True)
    notified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class AdvisoryAgent(Base):
    __tablename__ = "advisory_agents"

    customer_code: Mapped[str] = mapped_column(
        String(64), ForeignKey("customers.customer_code", ondelete="CASCADE"), primary_key=True)
    agent: Mapped[str] = mapped_column(String(32), primary_key=True)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")
    cadence_seconds: Mapped[int] = mapped_column(Integer, nullable=False, default=300, server_default="300")
    last_run_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    next_run_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_result: Mapped[dict | None] = mapped_column(JSONB, nullable=True)  # opened, resolved, error
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, onupdate=_now, nullable=False)
    updated_by: Mapped[str | None] = mapped_column(String(128), nullable=True)


class AdvisoryAgentRun(Base):
    __tablename__ = "advisory_agent_runs"
    __table_args__ = (Index("ix_advisory_agent_runs_customer_started", "customer_code", "started_at"),)

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    customer_code: Mapped[str] = mapped_column(
        String(64), ForeignKey("customers.customer_code", ondelete="CASCADE"), nullable=False)
    agent: Mapped[str] = mapped_column(String(32), nullable=False)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    opened: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    resolved: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    error: Mapped[str | None] = mapped_column(Text, nullable=True)


class IssueNextStep(Base):
    """One step of a kind's "What to do next" list (chunk 324), for one company, and for one site
    or (site_id NULL) the whole company. The page shows a site's own list, then the company's,
    then the default in app/services/advisories/next_steps.py."""

    __tablename__ = "issue_next_steps"
    __table_args__ = (
        # One step per position of a list; NULLS NOT DISTINCT keeps a company-wide list (no site),
        # and a data space with no company, unique among themselves too.
        UniqueConstraint("customer_code", "company", "site_id", "kind", "position",
                         name="uq_issue_next_steps_position", postgresql_nulls_not_distinct=True),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    customer_code: Mapped[str] = mapped_column(
        String(64), ForeignKey("customers.customer_code", ondelete="CASCADE"), nullable=False)
    #: The WMS company the list belongs to; NULL for a data space with no company.
    company: Mapped[str | None] = mapped_column(String(16), nullable=True)
    #: The site the list is for; NULL is the company's own list, used by every site without one.
    site_id: Mapped[str | None] = mapped_column(String(16), nullable=True)
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    position: Mapped[int] = mapped_column(Integer, nullable=False)
    title: Mapped[str] = mapped_column(String(120), nullable=False)
    line: Mapped[str | None] = mapped_column(String(240), nullable=True)
    #: The catalogue action the step would take (next_steps.ACTIONS); NULL is a step to read only.
    action: Mapped[str | None] = mapped_column(String(48), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, onupdate=_now, nullable=False)
    updated_by: Mapped[str | None] = mapped_column(String(128), nullable=True)


class StockLevelSetting(Base):
    """One number that decides a stock level, set for a site or (item_number set) for one item at
    a site (chunk 336). A setting not stored here is the site's, then the default in
    app/services/advisories/levels.py; a high and its medium are stored and removed together."""

    __tablename__ = "stock_level_settings"
    __table_args__ = (
        # One value per setting of a scope; NULLS NOT DISTINCT keeps a site's own (no item) unique too.
        UniqueConstraint("customer_code", "company", "site_id", "item_number", "setting",
                         name="uq_stock_level_settings_scope", postgresql_nulls_not_distinct=True),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    customer_code: Mapped[str] = mapped_column(
        String(64), ForeignKey("customers.customer_code", ondelete="CASCADE"), nullable=False)
    #: The WMS company the setting was made in (the data space's enabled company), because an item
    #: number is a company's own (chunk 292); NULL in a data space with no company.
    company: Mapped[str | None] = mapped_column(String(16), nullable=True)
    #: The site the setting is for, as the issues carry it.
    site_id: Mapped[str] = mapped_column(String(16), nullable=False)
    #: The item the setting is for at that site; NULL is the whole site. As long as a fact's item.
    item_number: Mapped[str | None] = mapped_column(String(128), nullable=True)
    #: The key in levels.py: count.KG.high (a site, per unit), count.high (an item, its own unit),
    #: noise.high_share, noise.gap_share, noise.gap_units, release.high, release.medium.
    setting: Mapped[str] = mapped_column(String(32), nullable=False)
    value: Mapped[Decimal] = mapped_column(Numeric(14, 4), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, onupdate=_now, nullable=False)
    updated_by: Mapped[str | None] = mapped_column(String(128), nullable=True)


class StockNotRaised(Base):
    """A stock gap, or an item short on a few releases, that the level rules did not raise, with
    the reason (chunk 336). Replaced for a customer after each complete stock run, so a supervisor
    sees what was hidden and can change the setting that hid it."""

    __tablename__ = "stock_not_raised"
    __table_args__ = (Index("ix_stock_not_raised_customer_site", "customer_code", "company", "site_id"),)

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    customer_code: Mapped[str] = mapped_column(
        String(64), ForeignKey("customers.customer_code", ondelete="CASCADE"), nullable=False)
    #: The WMS company of the count or the release read, so a newly enabled company never shows
    #: another company's gaps (Codex review of PR #204).
    company: Mapped[str | None] = mapped_column(String(16), nullable=True)
    site_id: Mapped[str | None] = mapped_column(String(16), nullable=True)
    #: The issue kind it would have been: count_gap or chronic_short.
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    #: As long as a fact's item, so no item a count names can fail the run (Codex review of PR #204).
    item_number: Mapped[str] = mapped_column(String(128), nullable=False)
    #: The counted location, free text on the facts; NULL for an item short on releases.
    location: Mapped[str | None] = mapped_column(Text, nullable=True)
    #: The figures the page draws (counted, balance, gap, unit, share or releases) and the item's name.
    figures: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    reason: Mapped[str] = mapped_column(String(240), nullable=False)
    #: How near the line it was, 0 to 1 (its share of the rule that hid it), so the nearest come first.
    nearness: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    judged_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class StockLevelVersion(Base):
    """How many times a site's stock levels changed (chunk 336e): moved on with every save or reset,
    in the same transaction, and written with the site's LEVELS row, so the edge's table keeps the
    newest row and refuses one built from settings read before a later change."""

    __tablename__ = "stock_level_versions"
    __table_args__ = (
        UniqueConstraint("customer_code", "company", "site_id", name="uq_stock_level_versions_site",
                         postgresql_nulls_not_distinct=True),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    customer_code: Mapped[str] = mapped_column(
        String(64), ForeignKey("customers.customer_code", ondelete="CASCADE"), nullable=False)
    company: Mapped[str | None] = mapped_column(String(16), nullable=True)
    site_id: Mapped[str] = mapped_column(String(16), nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, onupdate=_now, nullable=False)
