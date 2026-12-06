# task.py — the reminders and schedules of the eSmart Eye Teams app (stage D, step 10)
#
#   A task is something that comes back at a time: a reminder (a note to oneself, with the latest
#   figures when it has a query attached) or a schedule (a question eSmart Eye runs for the
#   person on a rhythm, or whenever a condition holds). Both live on one table; `kind` tells them
#   apart. The schedule is data: `when` is the spec and `next_fire_at` the moment the consumer's
#   loop acts, so a restart loses nothing. teams_task_runs is the ledger, one row per planned
#   firing, unique, so a firing happens exactly once.
#
#   Program step 3 adds teams_task_proposals: a routine one person sets up for a colleague is a
#   proposal until the colleague answers. Accepting makes a task the colleague owns (marked
#   with who proposed it), so a run always reads with the access of the person it is for.
#
#   customer_code is a real foreign key, as on the access tables.

import uuid
from datetime import datetime, timezone

from sqlalchemy import Boolean, DateTime, ForeignKey, Index, Integer, String, Text, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.config.database import Base

TASK_KINDS = ("reminder", "schedule")
#: active: will fire; paused: kept, not firing; done: a reminder acted on or fired for good;
#: stopped: a schedule ended or deleted by its owner.
TASK_STATUSES = ("active", "paused", "done", "stopped")
TARGETS = ("me", "channel")
SHOW_AS = ("table", "chart", "summary")
#: sent: the clock or a by-hand run delivered it; done | skipped: the person's own tick (step 15);
#: missed: planned too long ago to send late; failed: the question or the delivery broke.
RUN_OUTCOMES = ("sent", "done", "skipped", "missed", "failed")
#: time: the clock; hand: "Run now"; tick: the person recording done or skipped (step 15).
RUN_TRIGGERS = ("time", "hand", "tick")
#: waiting: not answered yet; accepted: became the receiver's routine; declined: the receiver
#: said no; withdrawn: its sender took it back before an answer.
PROPOSAL_STATUSES = ("waiting", "accepted", "declined", "withdrawn")


def _now() -> datetime:
    return datetime.now(timezone.utc)


class TeamsTask(Base):
    __tablename__ = "teams_tasks"
    __table_args__ = (
        Index("ix_teams_tasks_due", "status", "next_fire_at"),
        Index("ix_teams_tasks_owner", "customer_code", "owner_object_id", "status"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    customer_code: Mapped[str] = mapped_column(
        String(64), ForeignKey("customers.customer_code", ondelete="CASCADE"), nullable=False)
    owner_object_id: Mapped[str] = mapped_column(String(128), nullable=False)
    owner_name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    site_id: Mapped[str | None] = mapped_column(String(16), nullable=True)
    #: The WMS company the routine is about, saved when it is made (chunk 296). A run reads this
    #: company only; NULL on a routine saved before that.
    company: Mapped[str | None] = mapped_column(String(16), nullable=True)
    #: The sites the routine reads, a fixed list saved when it is made (chunk 296): the one site
    #: of the view, or the owner's sites of that moment for "All sites". A run reads the ones its
    #: owner still has and never a site gained later. NULL on a routine saved before that.
    site_ids: Mapped[list | None] = mapped_column(JSONB(none_as_null=True), nullable=True)
    #: The spec: {"kind": "once", "at": iso} | {"kind": "recurring", "weekdays": [0..6], "time": "16:00"}
    #: | {"kind": "condition", "metric": "fill_rate", "op": "<", "value": 0.97, "cooldown_minutes": 60}
    when: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="active", server_default="active")
    next_fire_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_fired_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    fire_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    #: The question re-run on fire (a reminder "with the latest figures", every schedule).
    query_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    #: {"kind": "advisory", "advisory_id": ...} | {"kind": "delivery", "delivery_number", "departure_date"}
    skip_if: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    target: Mapped[str] = mapped_column(String(16), nullable=False, default="me", server_default="me")
    #: The group a schedule posts to (step 12); None for "me".
    target_group_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("notification_groups.id", ondelete="SET NULL"), nullable=True)
    #: chunk 306c: the one Teams channel a schedule posts to, chosen directly (Post to Teams); None =
    #: off. Old routines keep `target_group_id` until they are moved.
    target_channel_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("customer_notification_channels.id", ondelete="SET NULL"), nullable=True)
    show_as: Mapped[str] = mapped_column(String(16), nullable=False, default="table", server_default="table")
    until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_via: Mapped[str] = mapped_column(String(16), nullable=False, default="tab", server_default="tab")
    source: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)  # what it was made from
    #: The latest firing's words: {"text", "blocks", "at", "outcome"}; the card's "Right now".
    last_result: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    #: Who proposed it, when it was made by accepting a colleague's proposal (program step 3).
    proposed_by: Mapped[str | None] = mapped_column(String(128), nullable=True)
    proposed_by_name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    #: Failed runs since the last good one; at the limit the routine pauses itself.
    failed_in_a_row: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    #: Why eSmart Eye paused it, for the card; None for a pause the person made themselves.
    pause_reason: Mapped[str | None] = mapped_column(String(300), nullable=True)
    #: Whether its owner is told under the Teams bell when it has run (program step 3, slice 4).
    #: On for a new routine since chunk 255; the routines made before kept what they had.
    notify_bell: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, onupdate=_now, nullable=False)
    done_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class TeamsTaskProposal(Base):
    """A routine one person set up for a colleague, until the colleague answers."""

    __tablename__ = "teams_task_proposals"
    __table_args__ = (
        Index("ix_teams_task_proposals_receiver", "customer_code", "receiver_object_id", "status"),
        Index("ix_teams_task_proposals_sender", "customer_code", "sender_object_id", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    customer_code: Mapped[str] = mapped_column(
        String(64), ForeignKey("customers.customer_code", ondelete="CASCADE"), nullable=False)
    sender_object_id: Mapped[str] = mapped_column(String(128), nullable=False)
    sender_name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    receiver_object_id: Mapped[str] = mapped_column(String(128), nullable=False)
    receiver_name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    #: The routine as proposed: kind, title, when, query_text, note, show_as, until.
    fields: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="waiting", server_default="waiting")
    #: The routine made from it when it was accepted.
    task_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("teams_tasks.id", ondelete="SET NULL"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, nullable=False)
    answered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class TeamsTaskRun(Base):
    __tablename__ = "teams_task_runs"
    __table_args__ = (
        UniqueConstraint("task_id", "planned_at", name="uq_teams_task_runs_planned"),
        Index("ix_teams_task_runs_customer_started", "customer_code", "started_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    task_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("teams_tasks.id", ondelete="CASCADE"), nullable=False)
    customer_code: Mapped[str] = mapped_column(
        String(64), ForeignKey("customers.customer_code", ondelete="CASCADE"), nullable=False)
    planned_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    outcome: Mapped[str] = mapped_column(String(16), nullable=False, default="sent", server_default="sent")
    text: Mapped[str | None] = mapped_column(Text, nullable=True)
    blocks: Mapped[list | None] = mapped_column(JSONB, nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    #: The scope the run was allowed to read, decided once when it started (chunk 297): the
    #: company, and the saved sites its owner had at that moment (cut down to the view for a run
    #: by hand). The result is labelled and its delivery checked with these, never with what the
    #: dashboard shows later. NULL on a run made before that.
    company: Mapped[str | None] = mapped_column(String(16), nullable=True)
    site_ids: Mapped[list | None] = mapped_column(JSONB(none_as_null=True), nullable=True)
    # step 15: how the run was triggered, by whom, and the person's own note
    trigger: Mapped[str] = mapped_column(String(8), nullable=False, default="time", server_default="time")
    by_object_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    by_name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    #: The agent run that answered this run's question (chunk 221); null for a run with no question.
    trace_id: Mapped[str | None] = mapped_column(String(64), nullable=True)


class TeamsTaskTemplate(Base):
    """A routine an Admin published for others to adopt (chunk 299). It is not a routine: it
    never runs, and it names no owner, no destination and none of its publisher's sites."""

    __tablename__ = "teams_task_templates"
    __table_args__ = (
        Index("ix_teams_task_templates_company", "customer_code", "company", "retired_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    customer_code: Mapped[str] = mapped_column(
        String(64), ForeignKey("customers.customer_code", ondelete="CASCADE"), nullable=False)
    #: The WMS company it was published for: the one in use at that moment.
    company: Mapped[str] = mapped_column(String(16), nullable=False)
    #: The sites it is for, sorted; NULL means every site of the company.
    site_ids: Mapped[list | None] = mapped_column(JSONB(none_as_null=True), nullable=True)
    #: The routine as published: kind, title, when (a suggested time), query_text, note, show_as.
    fields: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    published_by: Mapped[str] = mapped_column(String(128), nullable=False)
    published_by_name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, nullable=False)
    #: When an Admin took it out of the list; the routines made from it stay as they are.
    retired_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    retired_by: Mapped[str | None] = mapped_column(String(128), nullable=True)
