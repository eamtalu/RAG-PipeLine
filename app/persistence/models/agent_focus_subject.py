# agent_focus_subject.py - what one turn of an Ask conversation was about, as fields
#
#   After a run that read data inside a conversation, the gateway saves one row: the site that
#   was selected, the arguments of the run's data tool calls (route, item, day, filters) and how
#   they are known (the person's own words, or only a tool argument). Before the next question
#   the newest rows of the conversation are read back and offered to the intent classifier.
#
#   The row holds NO question text, NO answer text and NO figure: figures are fetched again.
#   It also records which sites the run could read, so that it is recalled only by someone who
#   still holds every one of them.
#
#   customer_code is the soft tenant key. partition keeps Test mode apart from Live ("" = Live).
#   Rows go with the conversation history's retention, a tenant purge and a person's deletion.

import uuid
from datetime import datetime

from sqlalchemy import Boolean, DateTime, Index, String
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.config.database import Base


class AgentFocusSubject(Base):
    __tablename__ = "agent_focus_subjects"
    __table_args__ = (
        # the one read: "the newest subjects of this conversation"
        Index("ix_agent_focus_subjects_conversation", "customer_code", "conversation_id",
              "asked_at"),
        # a person's deletion removes theirs
        Index("ix_agent_focus_subjects_user", "customer_code", "sender_object_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    request_id: Mapped[str] = mapped_column(String(128), unique=True, nullable=False)
    subject_id: Mapped[str] = mapped_column(String(32), nullable=False)
    customer_code: Mapped[str] = mapped_column(String(64), nullable=False)
    conversation_id: Mapped[str] = mapped_column(String(256), nullable=False)
    partition: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    sender_object_id: Mapped[str] = mapped_column(String(128), nullable=False)
    site_id: Mapped[str | None] = mapped_column(String(16), nullable=True)
    asked_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    # {"tools": "at_risk_vans", "route": "14", "day": "2026-12-17"}: argument name -> value used
    fields: Mapped[dict] = mapped_column(JSONB, nullable=False)
    # {"route": "user_words", "day": "tool_args"}: how each field is known
    sources: Mapped[dict] = mapped_column(JSONB, nullable=False)
    # the strongest source among the fields, for reading the table by eye
    provenance: Mapped[str] = mapped_column(String(32), nullable=False)
    # The sites the run could read, from its data scope: ["BRI"] with Brighton selected,
    # ["BRI", "LON"] on All sites for someone holding both. site_id above is only the view that
    # was selected ("all" is a label, not a list). covers_every_site = the scope read every site
    # of the customer. A subject is read back only by a scope that holds all of these today.
    # The data space and the one enabled company the run read in, from the same scope. A site
    # id means a different warehouse under another company, and a person in Test reads another
    # space, so a subject is read back only inside the same space and company.
    data_space: Mapped[str] = mapped_column(String(64), nullable=False)
    company: Mapped[str | None] = mapped_column(String(64), nullable=True)
    covered_sites: Mapped[list] = mapped_column(JSONB, nullable=False)
    covers_every_site: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
