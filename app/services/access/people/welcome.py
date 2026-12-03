"""The welcome bell (chunks 262 to 268): telling a person who has eSmart Eye that they were
created, approved, activated or restored, and the record that an install link was sent.

A bell reaches only a person who has the app, and since chunk 268 nobody installs it for anyone
(owner, 1 Dec 2026): people add it themselves from an install link (`invite_link.py`). So an invite
rings no bell; recording that a link was sent remembers the moment on a signed-in person, and the
page shows them the pin screen again after it. A welcome row is written in the same transaction as
the user change, so it is queued exactly once. People shows the newest welcome of each person and
"App removed" for someone Microsoft says no longer has the app; an Admin can send a refused
welcome again. Used by `users.py`, the access mirror (People) and the admin commands.
"""
from __future__ import annotations

import re
import uuid
from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.persistence.models.access import TeamsUser
from app.persistence.models.teams_notification import WELCOME_KINDS, TeamsNotification
from app.services.access import audit

if TYPE_CHECKING:
    from app.services.access.people.users import Actor

#: Why a person is welcomed (chunk 269): the backend says the occasion, the edge words it in Teams'
#: terms ("You're invited to eSmart Eye", where to open the app), so the backend holds no Teams
#: wording. For a welcome-kind row the title is its occasion.
OCCASIONS = ("created", "approved", "restored")
#: The kind of bell each occasion rings.
OCCASION_KIND = {"created": "user_welcome", "approved": "user_welcome", "restored": "access_restored"}
#: How Microsoft refuses a bell to a person without the app: "Failed to find Teams application
#: '...' within the recipient's installed applications" (seen 28 Nov 2026), or, because the bell
#: permission exists for a person only while the app is installed for them, "Missing role
#: permissions on the request. API requires one of 'TeamsActivity.Send, ..." (seen 1 Dec 2026).
NOT_INSTALLED = re.compile(
    r"installed application|not installed|API requires one of 'TeamsActivity\.Send", re.I)
#: The outcomes an Admin may send again; a sent or queued welcome never is, so nobody gets two.
RESENDABLE = ("refused", "failed", "expired", "not_configured", "skipped")


def occasion_for_activation(previous_status: str | None, new_status: str | None) -> str | None:
    """Which welcome occasion a status change is, if any.

    >>> occasion_for_activation("pending", "active"), occasion_for_activation("deactivated", "active")
    ('created', 'restored')
    >>> occasion_for_activation("active", "active"), occasion_for_activation("active", "deactivated")
    (None, None)
    """
    if new_status != "active" or previous_status == "active":
        return None
    return "created" if previous_status in (None, "pending") else "restored"


async def queue(db: AsyncSession, user: TeamsUser, occasion: str, *, now: datetime) -> TeamsNotification:
    """Write one welcome for one person, for one occasion; nothing commits here.

    (u-sam created) -> queued user_welcome titled "created" ; (u-sam restored) -> queued
    access_restored titled "restored" ; (an unknown occasion) -> ValueError
    """
    if occasion not in OCCASIONS:
        raise ValueError(f"not a welcome occasion: {occasion!r}")
    row = TeamsNotification(
        id=uuid.uuid4(), customer_code=user.customer_code, object_id=user.object_id,
        email=None if user.object_id else user.email, user_id=user.id,
        kind=OCCASION_KIND[occasion],
        # the moment makes it unique, so a person welcomed again later gets a new row, while the
        # same change is never queued twice
        subject_id=f"{occasion}:{user.id}:{now.isoformat()}", title=occasion, text="", tab="home",
        # chunk 275: held until the person's access row is mirrored with this change
        status="awaiting_source", attempts=0, created_at=now)
    db.add(row)
    await db.flush()
    return row


async def latest_by_user(db: AsyncSession, customer_code: str) -> dict[uuid.UUID, dict]:
    """The newest welcome of each user of one customer, as People shows it.

    (Jo's welcome refused) -> {jo.id: {"status": "refused", "kind": ..., "reason": ..., "at": ...}}
    """
    rows = (await db.execute(
        select(TeamsNotification)
        .where(TeamsNotification.customer_code == customer_code,
               TeamsNotification.user_id.is_not(None),
               TeamsNotification.kind.in_(WELCOME_KINDS))
        .order_by(TeamsNotification.created_at))).scalars()
    shown: dict[uuid.UUID, dict] = {}
    for row in rows:
        # a welcome held for its source (chunk 275) is on its way, as People says of a queued one
        status = "queued" if row.status == "awaiting_source" else row.status
        shown[row.user_id] = {"status": status, "kind": row.kind, "reason": row.error,
                              "at": (row.sent_at or row.created_at).isoformat()}
    return shown


async def resend(db: AsyncSession, user: TeamsUser, *, actor: "Actor", now: datetime) -> TeamsNotification:
    """Send a person's welcome again: the same row queued afresh, or a first one; audited.

    (refused yesterday) -> the same row, queued, attempts 0 ; (never welcomed) -> a new row ;
    (sent, or still queued) -> ValueError, so nobody gets two
    """
    # Step 1: Find the newest welcome, because sending again means that one, not a new bell
    row = (await db.execute(
        select(TeamsNotification)
        .where(TeamsNotification.user_id == user.id, TeamsNotification.kind.in_(WELCOME_KINDS))
        .order_by(TeamsNotification.created_at.desc()).limit(1))).scalar_one_or_none()
    if user.status not in ("active", "pending"):
        raise ValueError(f"{user.display_name} is {user.status}; restore them first")
    # a pending invite has no app yet, so no bell can reach them (chunk 268)
    if user.object_id is None:
        raise ValueError(f"{user.display_name} has not added eSmart Eye yet; send them the install "
                         "link instead")
    if row is not None and row.status == "sent":
        raise ValueError(f"{user.display_name}'s welcome was already delivered")
    if row is not None and row.status in ("queued", "awaiting_source"):
        raise ValueError(f"{user.display_name}'s welcome is already on its way")
    # Step 2: Queue it again as the same row, so the ledger keeps one welcome per change and a
    # later success can never be followed by an older failure ringing again
    if row is None:
        row = await queue(db, user, "created", now=now)
    else:
        row.status, row.attempts, row.error, row.sent_at = "queued", 0, None, None
        # delivery drops what is older than 12 hours; sending again starts the clock again
        row.created_at, row.hold_until = now, None
    await audit.record_event(
        db, user.customer_code, actor_object_id=actor.object_id, actor_name=actor.name,
        actor_kind=actor.kind, action="access.welcome_resent", capability_code="manage_users",
        decision="allowed", subject_kind="user", subject_id=user.object_id or user.email,
        text=f"{actor.name or actor.object_id} sent {user.display_name}'s welcome again", at=now)
    return row


def is_not_installed(error: str | None) -> bool:
    """Whether Microsoft refused a bell because the person does not have the app.

    >>> is_not_installed("NotFound: ... within the recipient's installed applications")
    True
    >>> is_not_installed("install: Forbidden: blocked by policy"), is_not_installed(None)
    (False, False)
    """
    return bool(error) and not error.startswith("install:") and bool(NOT_INSTALLED.search(error))


async def app_removed_by_object_id(db: AsyncSession, customer_code: str) -> dict[str, str]:
    """The people whose newest answered bell was refused as "not installed", and when (chunk 263).

    (Sam: sent 09:00, refused not installed 10:00) -> {"u-sam": "...10:00..."} ; (sent again at
    11:00) -> {} ; (refused for another reason) -> {}
    """
    rows = (await db.execute(
        select(TeamsNotification.object_id, TeamsNotification.status, TeamsNotification.error,
               TeamsNotification.created_at)
        .where(TeamsNotification.customer_code == customer_code,
               TeamsNotification.object_id.is_not(None),
               TeamsNotification.status.in_(("sent", "refused")))
        .order_by(TeamsNotification.created_at))).all()
    newest: dict[str, tuple[str, str | None, datetime]] = {}
    for object_id, status, error, created_at in rows:
        # only an answer about the app itself counts; a refusal for another reason says nothing
        if status == "sent" or is_not_installed(error):
            newest[object_id] = (status, error, created_at)
    return {oid: at.isoformat() for oid, (status, _e, at) in newest.items() if status == "refused"}


async def record_install_link_sent(db: AsyncSession, user: TeamsUser, *, actor: "Actor",
                                   now: datetime) -> None:
    """Record that an Admin sent a person the install link; audited, and no bell (chunk 268).

    (Sam, signed in, removed the app) -> app_readded_at now, so his next open shows the pin
    screen again ; (Jo, pending invite) -> audited only, her first open shows it anyway
    """
    # Step 1: Remember the moment on a signed-in person, because the page compares it with when
    # they last confirmed the pin screen (chunk 266); an invite has never seen it
    if user.object_id is not None:
        user.app_readded_at = now
    await audit.record_event(
        db, user.customer_code, actor_object_id=actor.object_id, actor_name=actor.name,
        actor_kind=actor.kind, action="access.install_link_sent", capability_code="manage_users",
        decision="allowed", subject_kind="user", subject_id=user.object_id or user.email,
        text=f"{actor.name or actor.object_id} sent {user.display_name} the install link", at=now)
