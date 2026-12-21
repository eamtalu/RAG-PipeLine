# agent_pending_choice.py - one open clarification card of an Ask conversation
#
#   When a follow-up fits two earlier subjects equally, the person is shown a card with one
#   button per subject. This row is that open choice: the question to continue, what was already
#   decided about it (kind of work, tool groups), the subjects on offer, and the view it was
#   asked in (selected site, data space, company). A button press claims the row exactly once.
#
#   It holds the question's text, which is why it lives minutes, not months: it expires after
#   half an hour, is closed by the next message of the conversation, and expired rows are
#   deleted by the retention loop. It holds no answer and no figure.
#
#   customer_code is the soft tenant key; a tenant purge and a person's deletion remove rows.

import uuid
from datetime import datetime

from sqlalchemy import DateTime, Index, String, Text
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.config.database import Base


class AgentPendingChoice(Base):
    __tablename__ = "agent_pending_choices"
    __table_args__ = (
        # closing the open cards of a conversation, and a person's deletion
        Index("ix_agent_pending_choices_conversation", "customer_code", "conversation_id"),
        Index("ix_agent_pending_choices_user", "customer_code", "sender_object_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    choice_id: Mapped[str] = mapped_column(String(32), unique=True, nullable=False)
    customer_code: Mapped[str] = mapped_column(String(64), nullable=False)
    conversation_id: Mapped[str] = mapped_column(String(256), nullable=False)
    partition: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    sender_object_id: Mapped[str] = mapped_column(String(128), nullable=False)
    # the view the card was asked in; a press from another view claims nothing
    site_id: Mapped[str | None] = mapped_column(String(16), nullable=True)
    data_space: Mapped[str] = mapped_column(String(64), nullable=False)
    company: Mapped[str | None] = mapped_column(String(64), nullable=True)
    question: Mapped[str] = mapped_column(Text, nullable=False)
    subject_ids: Mapped[list] = mapped_column(JSONB, nullable=False)
    # {"work": "lookup", "capabilities": ["analytics"], "command_tool": null}
    decision: Mapped[dict] = mapped_column(JSONB, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    # set by the one claim that wins, or when a later message closes the card
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
