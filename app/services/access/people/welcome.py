"""The welcome bell (chunk 262): a person who is invited, created or given their access back gets
eSmart Eye installed for them and one bell that opens Home.

The row is written in the same transaction as the user change, so a welcome is queued exactly
once; the consumer's bell delivery hands it to the edge with `install_first`, and the edge
installs the app before ringing. An invited person has no object id yet and is reached by email.
People shows the newest welcome of each person, and an Admin can send a failed one again.
Used by `users.py` (queueing), the access mirror (People) and the admin commands (send again).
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

#: Under every welcome-kind bell (chunk 267): a bell opens the app inside Activity, where Teams
#: shows no icon to pin, so it says where to open it from instead (owner, 1 Dec 2026).
OPEN_FROM_APPS = "Open it from Apps (+) in your Teams bar, then pin it"
#: What each kind of welcome says: the bell's line and the preview under it.
WORDS = {
    "user_welcome": ("You're invited to eSmart Eye", OPEN_FROM_APPS),
    "access_restored": ("Your eSmart Eye access has been restored", OPEN_FROM_APPS),
}
#: The bell for an approved access request (chunk 265): the welcome kind, in its own words.
APPROVED_WORDS = ("Your eSmart Eye access is approved", OPEN_FROM_APPS)
#: The re-add bell (chunk 263): the same kind as a welcome, so it installs first, in its own words.
READD_WORDS = ("eSmart Eye is back in your Teams", OPEN_FROM_APPS)
#: How Microsoft refuses a bell to a person without the app: "Failed to find Teams application
#: '...' within the recipient's installed applications" (seen 28 Nov 2026), or, because the bell
#: permission exists for a person only while the app is installed for them, "Missing role
#: permissions on the request. API requires one of 'TeamsActivity.Send, ..." (seen 1 Dec 2026).
NOT_INSTALLED = re.compile(
    r"installed application|not installed|API requires one of 'TeamsActivity\.Send", re.I)
#: The outcomes an Admin may send again; a sent or queued welcome never is, so nobody gets two.
RESENDABLE = ("refused", "failed", "expired", "not_configured", "skipped")


def kind_for_activation(previous_status: str | None, new_status: str | None) -> str | None:
    """Which welcome a status change earns, if any.

    >>> kind_for_activation("pending", "active"), kind_for_activation("deactivated", "active")
    ('user_welcome', 'access_restored')
    >>> kind_for_activation("active", "active"), kind_for_activation("active", "deactivated")
    (None, None)
    """
    if new_status != "active" or previous_status == "active":
        return None
    return "user_welcome" if previous_status in (None, "pending") else "access_restored"


async def queue(db: AsyncSession, user: TeamsUser, kind: str, *, now: datetime,
                words: tuple[str, str] | None = None) -> TeamsNotification:
    """Write one welcome for one user, by object id or, for an invite, by email; nothing commits.

    (invited jo@cust.com) -> queued user_welcome to the email ; (u-sam restored) -> queued
    access_restored to u-sam
    """
    if kind not in WELCOME_KINDS:
        raise ValueError(f"not a welcome kind: {kind!r}")
    title, text = words or WORDS[kind]
    row = TeamsNotification(
        id=uuid.uuid4(), customer_code=user.customer_code, object_id=user.object_id,
        email=None if user.object_id else user.email, user_id=user.id, kind=kind,
        # the moment makes it unique, so a person invited again after being removed is welcomed
        # again, while the same change is never queued twice
        subject_id=f"{kind}:{user.id}:{now.isoformat()}", title=title, text=text, tab="home",
        status="queued", attempts=0, created_at=now)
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
        shown[row.user_id] = {"status": row.status, "kind": row.kind, "reason": row.error,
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
    if row is not None and row.status == "sent":
        raise ValueError(f"{user.display_name}'s welcome was already delivered")
    if row is not None and row.status == "queued":
        raise ValueError(f"{user.display_name}'s welcome is already on its way")
    # Step 2: Queue it again as the same row, so the ledger keeps one welcome per change and a
    # later success can never be followed by an older failure ringing again
    if row is None:
        row = await queue(db, user, "user_welcome", now=now)
    else:
        row.status, row.attempts, row.error, row.sent_at = "queued", 0, None, None
        # delivery drops what is older than 12 hours; sending again starts the clock again
        row.created_at, row.hold_until = now, None
        # an invite claimed since the first try is now reached by object id
        if user.object_id and row.object_id is None:
            row.object_id, row.email = user.object_id, None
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


async def readd_app(db: AsyncSession, user: TeamsUser, *, actor: "Actor", now: datetime) -> TeamsNotification:
    """Install eSmart Eye again for someone who removed it, with one bell; audited (chunk 263).

    (Sam, active, app removed) -> a queued welcome-kind row "eSmart Eye is back in your Teams" ;
    (one already on its way) -> ValueError ; (an invite not signed in yet) -> ValueError
    """
    # Step 1: Only a signed-in, active person can have removed the app; an invite uses Send again
    if user.object_id is None:
        raise ValueError(f"{user.display_name} has not signed in yet; use Send again for the invite")
    if user.status != "active":
        raise ValueError(f"{user.display_name} is {user.status}; restore them first")
    queued = (await db.execute(
        select(TeamsNotification.id)
        .where(TeamsNotification.user_id == user.id, TeamsNotification.kind.in_(WELCOME_KINDS),
               TeamsNotification.status == "queued").limit(1))).first()
    if queued is not None:
        raise ValueError(f"a bell for {user.display_name} is already on its way")
    # Step 2: The same kind as a welcome, so the edge installs the app before it rings; the
    # moment is kept on the user so their next open shows the pin screen again (chunk 266)
    row = await queue(db, user, "user_welcome", now=now, words=READD_WORDS)
    user.app_readded_at = now
    await audit.record_event(
        db, user.customer_code, actor_object_id=actor.object_id, actor_name=actor.name,
        actor_kind=actor.kind, action="access.app_readded", capability_code="manage_users",
        decision="allowed", subject_kind="user", subject_id=user.object_id,
        text=f"{actor.name or actor.object_id} re-added eSmart Eye for {user.display_name}", at=now)
    return row
