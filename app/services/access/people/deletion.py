"""Deleting a person completely (chunk 274, edge step 75; owner's decisions of 3 Dec 2026).

An Admin deletes someone already deactivated, or an invite withdrawn or expired. Their user row,
their own routines and watches, their group places, settings, Ask history and quota go; an
advisory assigned to them goes back to unassigned; their open requests are withdrawn and an
approved access request ends (chunk 328). Every earlier audit line stays and one more says who
deleted them. The edge rows keyed by the person are removed after the commit (`remove_edge_rows`).
Used by app/services/access/admin_commands.py.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import delete, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.persistence.models.access import AccessApproval, TeamsUser
from app.persistence.models.advisory import Advisory
from app.persistence.models.agent_focus_subject import AgentFocusSubject
from app.persistence.models.agent_pending_choice import AgentPendingChoice
from app.persistence.models.notification_group import NotificationGroupMember
from app.persistence.models.preference import Preference
from app.persistence.models.quota_window import QuotaWindow
from app.persistence.models.task import TeamsTask, TeamsTaskProposal
from app.persistence.models.teams_conversation import TeamsConversation
from app.persistence.models.teams_conversation_turn import TeamsConversationTurn
from app.persistence.models.teams_notification import TeamsNotification
from app.persistence.models.watch import Watch, WatchNotNow
from app.services.access import audit
from app.services.access.people import access_requests, users
from app.services.teams.mirror import MirrorWriter
from app.services.teams.mirror_rows import KEY_LAYOUT, invite_key

#: The edge rows keyed by one person, removed when they are deleted.
PERSON_ROWS = ("user_access", "user_tasks", "user_task_runs", "user_groups", "user_watches",
               "user_prefs", "user_inbox", "user_history", "access_request")


@dataclass(frozen=True)
class DeletedPerson:
    """Who was deleted and what the edge must forget about them."""

    name: str
    object_id: str | None
    email: str | None
    #: the edge jobs of their Ask turns, each a USER#<id>#TURN#<job> row
    turn_job_ids: tuple[str, ...]
    counts: dict[str, int]


def refusal_for(user: TeamsUser, actor_object_id: str, now: datetime) -> str | None:
    """Why this person may not be deleted yet, or None when they may.

    (deactivated Steve, by Ada) -> None ; (active Steve) -> "Deactivate ... first" ;
    (Ada deleting Ada) -> "you cannot delete yourself" ; (open invite) -> "Withdraw ... first"
    """
    if user.object_id is not None and user.object_id == actor_object_id:
        return "you cannot delete yourself"
    if user.object_id is None:
        is_closed = user.status in ("deactivated", "expired") or users.is_invite_expired(user, now)
        return None if is_closed else f"Withdraw the invite for {user.display_name} first."
    if user.status != "deactivated":
        return f"Deactivate {user.display_name} first; only a deactivated person can be deleted."
    return None


async def delete_person(db: AsyncSession, user: TeamsUser, *, actor: users.Actor,
                        now: datetime) -> DeletedPerson:
    """Delete the person and what is theirs, in the caller's transaction, with one audit line.

    (deactivated Steve with 2 routines) -> DeletedPerson(name "Steve Example", counts
    {"routines": 2, ...}) ; the caller has checked `refusal_for` and commits
    """
    customer_code, oid = user.customer_code, user.object_id
    counts: dict[str, int] = {}
    turn_job_ids: tuple[str, ...] = ()
    # Step 1: What only a signed-in person has, keyed by their object id; an invite never signed in,
    # so it owns nothing but its row
    if oid:
        turn_job_ids = tuple(j for j in (await db.execute(
            select(TeamsConversationTurn.job_id).where(
                TeamsConversationTurn.customer_code == customer_code,
                TeamsConversationTurn.sender_object_id == oid,
                TeamsConversationTurn.job_id.is_not(None)))).scalars() if j)
        owned = (
            ("routines", delete(TeamsTask).where(TeamsTask.customer_code == customer_code,
                                                 TeamsTask.owner_object_id == oid)),
            ("proposals", delete(TeamsTaskProposal).where(
                TeamsTaskProposal.customer_code == customer_code,
                or_(TeamsTaskProposal.sender_object_id == oid,
                    TeamsTaskProposal.receiver_object_id == oid))),
            ("watches", delete(Watch).where(Watch.customer_code == customer_code,
                                            Watch.owner_object_id == oid)),
            ("not_now", delete(WatchNotNow).where(WatchNotNow.customer_code == customer_code,
                                                  WatchNotNow.owner_object_id == oid)),
            ("group_places", delete(NotificationGroupMember).where(
                NotificationGroupMember.object_id == oid,
                NotificationGroupMember.group_id.in_(_customer_groups(customer_code)))),
            ("settings", delete(Preference).where(Preference.customer_code == customer_code,
                                                  Preference.subject_kind == "user",
                                                  Preference.subject_id == oid)),
            ("ask_turns", delete(TeamsConversationTurn).where(
                TeamsConversationTurn.customer_code == customer_code,
                TeamsConversationTurn.sender_object_id == oid)),
            ("ask_conversations", delete(TeamsConversation).where(
                TeamsConversation.customer_code == customer_code,
                TeamsConversation.sender_object_id == oid)),
            ("ask_subjects", delete(AgentFocusSubject).where(
                AgentFocusSubject.customer_code == customer_code,
                AgentFocusSubject.sender_object_id == oid)),
            ("ask_choices", delete(AgentPendingChoice).where(
                AgentPendingChoice.customer_code == customer_code,
                AgentPendingChoice.sender_object_id == oid)),
            ("quota", delete(QuotaWindow).where(QuotaWindow.customer_code == customer_code,
                                                QuotaWindow.user_id == oid)),
            ("bells", delete(TeamsNotification).where(
                TeamsNotification.customer_code == customer_code,
                TeamsNotification.object_id == oid)),
        )
        for name, statement in owned:
            counts[name] = (await db.execute(statement)).rowcount or 0
        # Step 2: What the team shares stays, only unhooked from them, so nobody loses an advisory
        counts["advisories_unassigned"] = (await db.execute(
            update(Advisory).where(Advisory.customer_code == customer_code,
                                   Advisory.assignee_object_id == oid)
            .values(assignee_object_id=None))).rowcount or 0
        # Step 3: Their open requests are withdrawn, so no Approver decides for someone gone
        counts["requests_withdrawn"] = (await db.execute(
            update(AccessApproval).where(AccessApproval.customer_code == customer_code,
                                         AccessApproval.requested_by == oid,
                                         AccessApproval.status == "pending")
            .values(status="withdrawn", decided_by=actor.object_id, decided_at=now))).rowcount or 0
        # Step 3b: Their approved access request ends (chunk 328), otherwise the Teams page reads
        # "approved" with no record behind it and waits on "Loading your access..." for ever
        counts["requests_ended"] = (await db.execute(
            update(AccessApproval).where(AccessApproval.customer_code == customer_code,
                                         AccessApproval.requested_by == oid,
                                         AccessApproval.kind == access_requests.KIND,
                                         AccessApproval.status == "approved")
            .values(status="ended", decided_by=actor.object_id, decided_at=now))).rowcount or 0
    # Step 4: The user row last; its sites, overrides and bells go with it by foreign key
    name, email = user.display_name, user.email
    await db.execute(delete(TeamsUser).where(TeamsUser.id == user.id))
    # Step 5: One more audit line, while every earlier line about them stays
    await audit.record_event(
        db, customer_code, actor_object_id=actor.object_id, actor_name=actor.name,
        actor_kind=actor.kind, action="access.user_deleted", capability_code="manage_users",
        decision="allowed", subject_kind="user", subject_id=oid or email,
        text=f"{actor.name or actor.object_id} deleted {name}", detail=counts, at=now)
    return DeletedPerson(name, oid, email, turn_job_ids, counts)


def _customer_groups(customer_code: str):
    from app.persistence.models.notification_group import NotificationGroup

    return select(NotificationGroup.id).where(NotificationGroup.customer_code == customer_code)


async def remove_edge_rows(mirror: MirrorWriter, customer_code: str, person: DeletedPerson) -> int:
    """Remove every edge row keyed by the deleted person; how many removals were asked.

    (Steve with 1 Ask turn) -> 10 (9 person rows and 1 turn) ; (an invite) -> 1 (its invite row)
    """
    keys: list[tuple[str, str]] = []
    # Step 1: An invite is known to the edge only by the hash of its email
    if person.email and person.object_id is None:
        keys.append(KEY_LAYOUT["invite_access"].key(customer_code, user_id=invite_key(person.email)))
    # Step 2: A signed-in person has one row per area, and one per Ask turn
    if person.object_id:
        keys += [KEY_LAYOUT[row].key(customer_code, user_id=person.object_id) for row in PERSON_ROWS]
        keys += [KEY_LAYOUT["history_turn"].key(customer_code, user_id=person.object_id, job_id=j)
                 for j in person.turn_job_ids]
    for pk, sk in keys:
        await mirror.remove(pk, sk)
    return len(keys)
