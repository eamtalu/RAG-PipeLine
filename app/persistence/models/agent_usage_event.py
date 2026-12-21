# agent_usage_event.py - one usage record per agent run: who, where, what ran, how it ended, cost
#
#   The gateway hands one record per run to the usage log, whatever way the run ended (answered,
#   declined, withheld, failed). request_id is one per message from a person and repeats when an
#   attempt is repeated; run_id is one per attempt (the run's trace id); parent_run_id names the
#   workflow run a step belongs to. model_calls lists the calls by provider, model and purpose.
#
#   The record holds NO question text, NO answer text and NO tool result: those stay in
#   agent_traces and the conversation history. That is what lets usage be shown by role and site.
#
#   customer_code is the soft tenant key, like agent_traces; a tenant purge deletes the rows and
#   the retention loop deletes rows older than AGENT_USAGE_RETENTION_DAYS.

import uuid
from datetime import datetime
from decimal import Decimal

from sqlalchemy import BigInteger, DateTime, Index, Integer, Numeric, String
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.config.database import Base


class AgentUsageEvent(Base):
    __tablename__ = "agent_usage_events"
    __table_args__ = (
        # the usage views read "this tenant's records of a window" and "the attempts of a request"
        Index("ix_agent_usage_events_customer_started", "customer_code", "started_at"),
        Index("ix_agent_usage_events_customer_request", "customer_code", "request_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    run_id: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    request_id: Mapped[str] = mapped_column(String(128), nullable=False)
    parent_run_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    customer_code: Mapped[str] = mapped_column(String(64), nullable=False)
    user_id: Mapped[str] = mapped_column(String(128), nullable=False)
    role_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    site_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    task: Mapped[str] = mapped_column(String(64), nullable=False)
    agent: Mapped[str] = mapped_column(String(32), nullable=False)
    tier: Mapped[str | None] = mapped_column(String(16), nullable=True)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    latency_ms: Mapped[int] = mapped_column(Integer, nullable=False)
    # answered | clarified | declined | fixed_reply | withheld | failed
    outcome: Mapped[str] = mapped_column(String(16), nullable=False)
    nudges: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    escalations: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    tool_rounds: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    # [{"provider", "model", "purpose", "calls", "failed_calls", "input_tokens",
    #   "output_tokens", "cached_tokens", "cache_write_tokens", "cost_usd"}]
    model_calls: Mapped[list] = mapped_column(JSONB, nullable=False)
    input_tokens: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    output_tokens: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    # USD for the whole run; NULL when any call ran on a model without a price
    cost_usd: Mapped[Decimal | None] = mapped_column(Numeric(14, 6), nullable=True)
