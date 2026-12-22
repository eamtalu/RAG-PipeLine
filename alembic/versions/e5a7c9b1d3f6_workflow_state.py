"""workflow_runs and workflow_steps: the orchestrator's state, so a stopped run can be resumed

Revision ID: e5a7c9b1d3f6
Revises: d3e5a7c9b1f4
Create Date: 2026-12-22

Chunk 408 (Gate 2 chunk H). A workflow runs stages of steps; the orchestrator stores the run when
it starts and each step when it starts and when it ends, with the step's typed result. After a
crash, resume reuses the finished steps and runs only the others. A step's foreign key is
(customer_code, run_id), so it can only belong to a run of its own tenant. Both tables are new
and empty, so plain CREATE INDEX takes no lock anyone waits on.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "e5a7c9b1d3f6"
down_revision = "d3e5a7c9b1f4"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "workflow_runs",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("run_id", sa.String(64), nullable=False),
        sa.Column("customer_code", sa.String(64), nullable=False),
        sa.Column("workflow", sa.String(64), nullable=False),
        sa.Column("workflow_version", sa.String(80), nullable=False),
        sa.Column("parent_run_id", sa.String(64), nullable=True),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("input", postgresql.JSONB(), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("claimed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("claimed_by", sa.String(64), nullable=False),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint("run_id", name="uq_workflow_runs_run_id"),
        sa.UniqueConstraint("customer_code", "run_id", name="uq_workflow_runs_customer_run"),
    )
    op.create_index(
        "ix_workflow_runs_customer_started", "workflow_runs", ["customer_code", "started_at"])
    op.create_table(
        "workflow_steps",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("run_id", sa.String(64), nullable=False),
        sa.Column("customer_code", sa.String(64), nullable=False),
        sa.Column("step_key", sa.String(64), nullable=False),
        sa.Column("stage", sa.Integer(), nullable=False),
        sa.Column("agent", sa.String(32), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("input", postgresql.JSONB(), nullable=False),
        sa.Column("output", postgresql.JSONB(), nullable=True),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("failure", sa.String(32), nullable=True),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(
            ["customer_code", "run_id"], ["workflow_runs.customer_code", "workflow_runs.run_id"],
            name="fk_workflow_steps_run", ondelete="CASCADE"),
        sa.UniqueConstraint("customer_code", "run_id", "step_key",
                            name="uq_workflow_steps_customer_run_step"),
    )


def downgrade() -> None:
    op.drop_table("workflow_steps")
    op.drop_index("ix_workflow_runs_customer_started", table_name="workflow_runs")
    op.drop_table("workflow_runs")
