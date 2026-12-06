"""Check triggers and what each one did (chunk 306c, eSmart Eye v2 Phase 4 Triggers).

A trigger is a person's rule: when a new issue of one of the four issue-based checks is found at a site
it covers, at High only or Medium or higher, on any day or weekdays only, tell its owner (Notify me)
and/or post one card to one Teams channel the owner may use. A firing is one trigger meeting one issue,
written once, so a trigger never tells anyone twice about the same issue. Written by
app/services/triggers/; read by the advisories runner (firing) and the edge mirror.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone

from sqlalchemy import Boolean, DateTime, ForeignKey, Index, String, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.config.database import Base

SEVERITIES = ("high", "medium")       # High only | Medium or higher
DAYS = ("any", "weekdays")
#: What became of one telling: sent | held (the hourly cap) | already_posted (that channel had the
#: issue) | skipped (a recheck failed; the owner was told why, without the result) | off (not chosen)
OUTCOMES = ("sent", "held", "already_posted", "skipped", "off")


def _now() -> datetime:
    return datetime.now(timezone.utc)


class TeamsTrigger(Base):
    __tablename__ = "teams_triggers"
    __table_args__ = (Index("ix_teams_triggers_owner", "customer_code", "owner_object_id"),)

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    customer_code: Mapped[str] = mapped_column(
        String(64), ForeignKey("customers.customer_code", ondelete="CASCADE"), nullable=False)
    #: The company of the data space when it was made; only issues of this company fire it.
    company: Mapped[str | None] = mapped_column(String(16), nullable=True)
    owner_object_id: Mapped[str] = mapped_column(String(128), nullable=False)
    #: One of the four issue-based checks of the Health check registry (`checks/registry.py`).
    check_id: Mapped[str] = mapped_column(String(32), nullable=False)
    min_severity: Mapped[str] = mapped_column(String(8), nullable=False, default="high", server_default="high")
    days: Mapped[str] = mapped_column(String(8), nullable=False, default="any", server_default="any")
    all_sites: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    #: The sites it covers while `all_sites` is false.
    site_ids: Mapped[list] = mapped_column(JSONB, nullable=False, default=list, server_default="[]")
    notify_me: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")
    #: The one Teams channel it posts to; None = Post to Teams is off.
    channel_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("customer_notification_channels.id", ondelete="SET NULL"), nullable=True)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")
    created_by: Mapped[str] = mapped_column(String(128), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, onupdate=_now, nullable=False)


class TeamsTriggerFiring(Base):
    __tablename__ = "teams_trigger_firings"
    __table_args__ = (
        UniqueConstraint("trigger_id", "advisory_id", name="uq_teams_trigger_firings_issue"),
        Index("ix_teams_trigger_firings_pool", "owner_object_id", "channel_id", "fired_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    trigger_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("teams_triggers.id", ondelete="CASCADE"), nullable=False)
    customer_code: Mapped[str] = mapped_column(String(64), nullable=False)
    advisory_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    #: The owner and channel at the moment it fired: the hourly cap is shared by an owner's triggers
    #: on one channel, so two triggers replacing one group never send more than that group did.
    owner_object_id: Mapped[str] = mapped_column(String(128), nullable=False)
    channel_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    bell: Mapped[str] = mapped_column(String(16), nullable=False)
    post: Mapped[str] = mapped_column(String(16), nullable=False)
    #: Why a telling was skipped, for the owner's notice and the audit; never the result.
    reason: Mapped[str | None] = mapped_column(String(300), nullable=True)
    fired_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, nullable=False)
