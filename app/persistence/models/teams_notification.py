# teams_notification.py - what a person is told under the Teams bell (program step 3, slice 4)
#
#   One row per thing worth telling one person, written in the same transaction as what it is
#   about (a routine's run, a watch's event), so it is queued exactly once. The consumer hands queued rows to the
#   edge, which speaks to Microsoft; the row then says what became of it. Kept as a ledger: it
#   is what makes "sent once" true across restarts, and what answers "was I told?".
#
#   customer_code is a real foreign key, as on the access tables.

import uuid
from datetime import datetime, timezone

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.config.database import Base

#: routine_ran: the person's own routine has run; routine_paused: it paused itself;
#: reminder_due: a reminder of theirs is due (it did not "run", so it is worded differently);
#: watch_alert: one of their own watches alerted.
#: user_welcome: the person was created, approved or activated and has the app (chunks 262,
#: 268). access_restored: a deactivated or dormant person is active again.
KINDS = ("routine_ran", "routine_paused", "reminder_due", "watch_alert", "user_welcome",
         "access_restored",
         # chunk 298: a result was made and then not delivered, because access or the channel's
         # scope changed in between; the notice carries the scope's label and no figures
         "routine_not_delivered",
         # chunk 306c: a check trigger told its owner (Notify me), or could not post to its channel and
         # says why without the result
         "trigger_fired", "trigger_not_posted")
#: The kinds People shows as a person's welcome.
WELCOME_KINDS = ("user_welcome", "access_restored")
#: queued: waiting to be handed to the edge; sent: Microsoft took it; refused: it said no (not
#: tried again); failed: three passing failures; not_configured: the edge has no Microsoft
#: secret; expired: too old to send late; skipped: more than the limit were held through the
#: person's quiet hours and this was one of the oldest.
#: awaiting_source (chunk 275): written with its source, released once that source is mirrored
STATUSES = ("awaiting_source", "queued", "sent", "refused", "failed", "not_configured", "expired",
            "skipped")


def _now() -> datetime:
    return datetime.now(timezone.utc)


class TeamsNotification(Base):
    __tablename__ = "teams_notifications"
    __table_args__ = (
        UniqueConstraint("kind", "subject_id", name="uq_teams_notifications_subject"),
        Index("ix_teams_notifications_queue", "status", "created_at"),
        Index("ix_teams_notifications_user", "user_id"),
        CheckConstraint("object_id IS NOT NULL OR email IS NOT NULL",
                        name="ck_teams_notifications_person"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    customer_code: Mapped[str] = mapped_column(
        String(64), ForeignKey("customers.customer_code", ondelete="CASCADE"), nullable=False)
    #: The Entra object id of the person told; NULL only for a welcome to an invited person,
    #: who has none until their first sign-in and is reached by `email` instead.
    object_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    #: The invited person's sign-in email, for a welcome sent before they have an object id.
    email: Mapped[str | None] = mapped_column(String(320), nullable=True)
    #: The user a welcome is about (chunk 262), so People can show what became of it; NULL for
    #: the other kinds. Removed with the user.
    user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("teams_users.id", ondelete="CASCADE"), nullable=True)
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    #: What it is about (a routine run's id, a watch event's id); with `kind` it is told once.
    subject_id: Mapped[str] = mapped_column(String(128), nullable=False)
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    #: The preview line; Teams shows the first 150 characters.
    text: Mapped[str] = mapped_column(String(150), nullable=False, default="", server_default="")
    #: The page of the app it opens.
    tab: Mapped[str] = mapped_column(String(32), nullable=False, default="home", server_default="home")
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="queued", server_default="queued")
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    error: Mapped[str | None] = mapped_column(String(300), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, nullable=False)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    #: The end of the person's quiet hours when it was queued inside them; not handed to the
    #: edge before then. None when it may go at once.
    hold_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
