"""The usage tool (stage D, step 18): how the app is used, from what it already records: who was
active and when (teams_users), the questions asked (teams_conversation_turns), the actions run and
the advisories acknowledged (audit_events). Offered only to a record that may manage users or
approve, since it names people. Every figure is a count the tables gave.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
import logging
import re
from typing import Any, Callable, Mapping

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.persistence.models.teams_conversation_turn import TeamsConversationTurn
from app.services import access

logger = logging.getLogger(__name__)

APP_USAGE = "app_usage"
USAGE_TOOL_NAMES = frozenset({APP_USAGE})
MAX_DAYS = 90
TOP = 10
#: what stands in for the names when the asker may not see them (chunk 391)
NAMES_HIDDEN = "Names are shown only to people who may manage users."
NAMES_NOT_ASKED = "Names are shown only when the person asks who, by name."
NAMES_VIEWED = "usage.names_viewed"
#: the words that make a question a request for people's names (chunk 394): "who", "whom",
#: "whose"; "which people / users / person"; "by name"; "names of"; "top askers"
_ASKS_WHO = re.compile(
    r"\b(who|whom|whose)\b|\bwhich\s+(people|person|persons|users?|colleagues?|staff)\b"
    r"|\bby\s+name\b|\bnames\s+of\b|\btop\s+askers?\b", re.IGNORECASE)

USAGE_TOOLS: list[dict[str, Any]] = [
    {
        "name": APP_USAGE,
        "description": (
            "How eSmart Eye itself is used over the last days: how many people were active and by role, "
            "how many questions were asked each day and by how many people, and which actions were run "
            "and how often. It returns counts and no names. Set names to true ONLY when the person "
            "explicitly asks who, by name (\"who asked the most?\"); names are then given to a person "
            "who manages users and to nobody else, and when the result says names are not shown, "
            "say so. Call it for questions about the app's users, traffic or activity (\"how many "
            "people used it in the last 7 days\"); it is not for the warehouse's own figures. "
            "Answer only with the counts it returns."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "days": {"type": "integer", "description": "How many days back, 1 to 90; 7 when not said."},
                "names": {"type": "boolean", "description": (
                    "True only when the person explicitly asks who, by name. Leave it out for "
                    "any question about how many.")},
            },
            "additionalProperties": False,
        },
    }
]


def may_read(record: access.AccessRecord | None) -> bool:
    """Whether a record may read usage: it manages users or approves.

    (admin) -> True ; (supervisor) -> False ; (None) -> False
    """
    if record is None or not record.is_active:
        return False
    return access.decide(record, "manage_users").is_allowed or access.decide(record, "approve").is_allowed


def is_asking_for_names(asked_text: str | None) -> bool:
    """Whether the person's own message asks who, by name. Code decides this from their words,
    so that a model that sets the tool's `names` flag wrongly cannot put names in an answer.

    >>> is_asking_for_names("who asked the most this week?")
    True
    >>> is_asking_for_names("how many people used the app this week?")
    False
    >>> is_asking_for_names(None)
    False
    """
    return bool(asked_text) and _ASKS_WHO.search(asked_text) is not None


def may_see_names(record: access.AccessRecord | None) -> bool:
    """Whether a record may be told who asked and who acknowledged: only someone who manages
    users. An approver who is not an admin reads the counts without any name (chunk 391).

    (admin) -> True ; (an approver who does not manage users) -> False ; (None) -> False
    """
    return record is not None and record.is_active and access.decide(record, "manage_users").is_allowed


async def usage_rows(db: AsyncSession, customer_code: str, *, days: int, now: datetime,
                     with_names: bool = True) -> dict[str, Any]:
    """The counts for the window: active people by role, questions per day, how many people
    asked, the actions; with names, also the top askers and who acknowledged advisories.

    ("acme", 7 days) -> {"days": 7, "people": {...}, "questions_per_day": [...], "askers": 4,
    "top_askers": [...], ...} ; (with_names=False) -> the same without "top_askers" and
    "advisories_acknowledged", and "names" says why
    """
    since = now - timedelta(days=days)
    # Step 1: Who was active, by role, against everyone who has access, so "12 of 30" reads at once;
    # access control owns those tables, so it counts them (chunk 219)
    people = await access.people_activity(db, customer_code, since=since)
    names = people.names
    # Step 2: The questions, per day and per person, from the stored turns
    per_day = await db.execute(
        select(func.date_trunc("day", TeamsConversationTurn.created_at).label("day"), func.count())
        .where(TeamsConversationTurn.customer_code == customer_code, TeamsConversationTurn.role == "user",
               TeamsConversationTurn.created_at >= since)
        .group_by("day").order_by("day"))
    per_person = await db.execute(
        select(TeamsConversationTurn.sender_object_id, func.count())
        .where(TeamsConversationTurn.customer_code == customer_code, TeamsConversationTurn.role == "user",
               TeamsConversationTurn.created_at >= since, TeamsConversationTurn.sender_object_id.is_not(None))
        .group_by(TeamsConversationTurn.sender_object_id).order_by(func.count().desc()).limit(TOP))
    # Step 3: The actions and the acknowledgements, from the audit log access control keeps
    by_action = await access.audit_action_counts(db, customer_code, since=since, limit=TOP * 2)
    acknowledged = await access.audit_actor_counts(db, customer_code, since=since,
                                                   action="advisory.acknowledge", limit=TOP)
    askers = per_person.all()
    counts = {
        "days": days, "since": since.isoformat(),
        "people": {"with_access": people.with_access, "active_in_window": people.active_in_window,
                   "by_role": [{"role": r, "active": n} for r, n in sorted(people.by_role.items())]},
        "questions_per_day": [{"day": d.date().isoformat(), "questions": n} for d, n in per_day.all()],
        # how many different people asked, among the most active; a count, never a name
        "askers": len(askers),
        "actions": [{"action": a, "count": n} for a, n in by_action],
    }
    # Step 4: Name people only for an asker who may manage users, so that who asks how much is
    # not readable by everyone who may approve a request
    if not with_names:
        return {**counts, "names": NAMES_HIDDEN}
    return {
        **counts,
        "top_askers": [{"name": names.get(oid, oid), "questions": n} for oid, n in askers],
        "advisories_acknowledged": [{"name": name or names.get(oid, oid), "count": n}
                                    for oid, name, n in acknowledged],
    }


async def run_usage_tool(db: AsyncSession, customer_code: str, actor_object_id: str, name: str,
                         args: Mapping[str, Any], *, now: datetime | None = None,
                         audit_session: Callable[[], Any] | None = None,
                         asked_text: str | None = None) -> str:
    """Run the usage tool for the asker: the counts as JSON, or the problem. Names are added
    only for someone who manages users, and only after the look was written to the audit log;
    `audit_session` opens the session that write is committed in (the tool's own session may
    be a read-only one).

    ("app_usage", {"days": 7}) by anyone who may read usage -> the counts without names ;
    ({"days": 7, "names": true}, asked_text "who asked the most?") by an admin -> the counts
    with names, one audit line first ; (the same flag, asked_text "how many ...?" or unknown)
    -> the counts without names ;
    (the same by an approver who does not manage users) -> the counts without names ;
    (a supervisor) -> problems ; (the audit line cannot be written) -> the counts without names
    """
    if name != APP_USAGE:
        return json.dumps({"problems": [f"unknown usage tool {name!r}"]})
    record = await access.access_record_for(db, customer_code, actor_object_id)
    if not may_read(record):
        return json.dumps({"problems": ["usage figures are for people who manage users or approve requests"]})
    try:
        days = max(1, min(MAX_DAYS, int(args.get("days") or 7)))
    except (TypeError, ValueError):
        days = 7
    now = now or datetime.now(timezone.utc)
    # Counts are the default, also for someone who manages users: a question about how many
    # must not put names in front of a model. Names need all four: the model asked for them,
    # the person's own message asks who (`asked_text`; unknown means no), the asker may manage
    # users, and the look was written to the audit log first.
    is_asked = args.get("names") is True and is_asking_for_names(asked_text)
    with_names = is_asked and may_see_names(record) and await _is_audited(
        db, customer_code, record, days=days, now=now, audit_session=audit_session)
    rows = await usage_rows(db, customer_code, days=days, now=now, with_names=with_names)
    if args.get("names") is True and not is_asked:
        rows["names"] = NAMES_NOT_ASKED
    return json.dumps(rows, default=str)


async def _is_audited(db: AsyncSession, customer_code: str, record: access.AccessRecord, *,
                      days: int, now: datetime, audit_session: Callable[[], Any] | None) -> bool:
    """Write the audit line for a look at usage by name; False when it could not be written.

    (an admin, a working audit session) -> True, one "usage.names_viewed" line committed ;
    (the audit session fails) -> False, so the names are not shown
    """
    event = dict(
        actor_object_id=record.object_id, actor_name=record.display_name, action=NAMES_VIEWED,
        capability_code="manage_users", decision="allowed", at=now,
        text=f"{record.display_name or record.object_id} viewed usage by name for the last "
             f"{days} days")
    try:
        if audit_session is None:
            await access.record_audit_event(db, customer_code, **event)  # the caller commits
            return True
        async with audit_session() as writer:
            await access.record_audit_event(writer, customer_code, **event)
            await writer.commit()
        return True
    except Exception:  # noqa: BLE001 - a look that cannot be recorded is a look that is not given
        logger.exception("usage.names_audit_failed customer=%s", customer_code)
        return False

