# workflow_run.py - workflow state: one row per workflow run and one per step (Gate 2, chunk H)
#
#   The orchestrator (app/agent/orchestration/orchestrator.py) stores a run when it starts and
#   each step when it starts and when it ends, with the step's typed result as JSON. After a
#   crash, resume reuses the steps that are done and runs only the others. A step never writes,
#   so running an unfinished step again repeats a read, never a change.
#
#   A run is owned by one process: claimed_by is its claim token and claimed_at its last
#   renewal (every few minutes while a stage runs, and at every saved step). Every write names
#   the token, so a process that lost the run cannot overwrite the new owner; a resume takes
#   over only a run nobody renewed for the lease (ten minutes), once.
#
#   A step belongs to its run in the same tenant: the foreign key is (customer_code, run_id),
#   so a step can never point at another tenant's run. failure is an approved code (timeout,
#   error, wrong_result, interrupted), never an exception's text. A tenant purge deletes the
#   rows, and the consumer's retention sweep deletes runs older than
#   AGENT_WORKFLOW_RETENTION_DAYS (30).

import uuid
from datetime import datetime

from sqlalchemy import DateTime, ForeignKeyConstraint, Index, Integer, String, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.config.database import Base


class WorkflowRun(Base):
    __tablename__ = "workflow_runs"
    __table_args__ = (
        UniqueConstraint("run_id", name="uq_workflow_runs_run_id"),
        # the target of the steps' tenant-scoped foreign key
        UniqueConstraint("customer_code", "run_id", name="uq_workflow_runs_customer_run"),
        # "this tenant's runs of a window, newest first"
        Index("ix_workflow_runs_customer_started", "customer_code", "started_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    run_id: Mapped[str] = mapped_column(String(64), nullable=False)
    customer_code: Mapped[str] = mapped_column(String(64), nullable=False)
    workflow: Mapped[str] = mapped_column(String(64), nullable=False)
    # the plan's version plus a fingerprint of its agents; resume refuses another version
    workflow_version: Mapped[str] = mapped_column(String(80), nullable=False)
    # what started the run, such as a schedule's firing; NULL when started by hand
    parent_run_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # running | done | partial | failed
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    input: Mapped[dict] = mapped_column(JSONB, nullable=False)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    claimed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    claimed_by: Mapped[str] = mapped_column(String(64), nullable=False)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class WorkflowStep(Base):
    __tablename__ = "workflow_steps"
    __table_args__ = (
        ForeignKeyConstraint(
            ["customer_code", "run_id"],
            ["workflow_runs.customer_code", "workflow_runs.run_id"],
            name="fk_workflow_steps_run", ondelete="CASCADE"),
        # also serves "this tenant's steps of a run", so no separate index
        UniqueConstraint("customer_code", "run_id", "step_key",
                         name="uq_workflow_steps_customer_run_step"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    run_id: Mapped[str] = mapped_column(String(64), nullable=False)
    customer_code: Mapped[str] = mapped_column(String(64), nullable=False)
    step_key: Mapped[str] = mapped_column(String(64), nullable=False)
    stage: Mapped[int] = mapped_column(Integer, nullable=False)
    agent: Mapped[str] = mapped_column(String(32), nullable=False)
    # running | done | failed
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    input: Mapped[dict] = mapped_column(JSONB, nullable=False)
    output: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    # timeout | error | wrong_result | interrupted
    failure: Mapped[str | None] = mapped_column(String(32), nullable=True)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
