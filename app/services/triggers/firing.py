"""Check triggers meeting a new issue: tell the owner, post one card, never twice (chunk 306c).

Called by the advisories runner for each new issue, after the legacy groups have had it. For every
enabled trigger that matches the issue (check, company, severity, days, site) one firing row is written;
a second tick, a retry or a restart finds it and does nothing. Before each telling the owner's access is
asked again, and before each post the owner's posting rights and the channel's scope too; a failed check
skips the post and tells the owner why, without the result. An owner's triggers on one channel share one
cap of five cards an hour, then one notice and, after the hour, one summary, as a group does, so two
triggers replacing one group never send more than it did. A channel gets one card per issue: one that
already had it (from a group or another trigger) is skipped as "already posted".
"""

from __future__ import annotations

import logging
from datetime import datetime
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.persistence.models.advisory import Advisory
from app.persistence.models.notification import CustomerNotificationChannel, NotificationDelivery
from app.persistence.models.notification import NotificationEvent as EventRow
from app.persistence.models.teams_trigger import TeamsTrigger, TeamsTriggerFiring
from app.services.groups import routing
from app.services.notifications.events import NotificationEvent
from app.services.tasks import delivery as task_delivery
from app.services.teams import bell, scope_label
from app.services.triggers import eligibility, store

logger = logging.getLogger(__name__)

#: Cards one owner's triggers may post to one channel in a clock hour.
CAP_PER_HOUR = 5
FIRED, NOT_POSTED = "trigger_fired", "trigger_not_posted"
EVENT, NOTICE_EVENT, SUMMARY_EVENT = "trigger", "trigger_cap", "trigger_summary"


def matches(trigger: TeamsTrigger, row, *, local_weekday: int) -> bool:
    """Whether a trigger takes this issue: its check, company, severity, day and site.

    >>> from types import SimpleNamespace as N
    >>> t = TeamsTrigger(check_id="counts_match", company="915", min_severity="high", days="weekdays",
    ...                  all_sites=False, site_ids=["BRI"])
    >>> issue = N(kind="count_gap", company="915", severity="high", site_id="BRI")
    >>> matches(t, issue, local_weekday=0), matches(t, issue, local_weekday=5)
    (True, False)
    >>> matches(t, N(kind="count_gap", company="915", severity="high", site_id="LON"), local_weekday=0)
    False
    >>> matches(t, N(kind="count_gap", company="920", severity="high", site_id="BRI"), local_weekday=0)
    False
    """
    if trigger.check_id not in store.checks_of_kind(row.kind) or trigger.company != row.company:
        return False
    if not store.is_severe_enough(trigger.min_severity, row.severity):
        return False
    if trigger.days == "weekdays" and local_weekday >= 5:
        return False
    return bool(trigger.all_sites or (row.site_id and row.site_id in (trigger.site_ids or [])))


async def _already_posted(db: AsyncSession, channel_id, advisory_id) -> bool:
    """Whether this channel already has a card about this issue, from a group or a trigger."""
    keys = (f"advisory:{advisory_id}", f"trigger-post:{channel_id}:{advisory_id}")
    found = await db.scalar(select(NotificationDelivery.id).join(EventRow, EventRow.id == NotificationDelivery.event_id)
                            .where(NotificationDelivery.channel_id == channel_id, EventRow.dedup_key.in_(keys)).limit(1))
    return found is not None


async def _sent_this_hour(db: AsyncSession, owner: str, channel_id, window: datetime) -> int:
    return await db.scalar(select(func.count()).select_from(TeamsTriggerFiring).where(
        TeamsTriggerFiring.owner_object_id == owner, TeamsTriggerFiring.channel_id == channel_id,
        TeamsTriggerFiring.post == "sent", TeamsTriggerFiring.fired_at >= window)) or 0


def _card(trigger: TeamsTrigger, row, customer_code: str) -> NotificationEvent:
    """The issue's card for one channel: the same words as the issue card, its owner named."""
    from app.services.advisories import runner as advisory_runner  # the runner calls this module

    base = advisory_runner.notification_for(row, customer_code)
    return base.model_copy(update={
        "event_type": EVENT, "dedup_key": f"trigger-post:{trigger.channel_id}:{row.id}",
        "target_channel_ids": [str(trigger.channel_id)],
        "payload": {**base.payload, "trigger_id": str(trigger.id),
                    "card_by": {"label": "Rule owner", "object_id": trigger.owner_object_id}}})


def _notice(trigger: TeamsTrigger, customer_code: str, window: datetime, tz: ZoneInfo) -> NotificationEvent:
    until = (window + routing.WINDOW).astimezone(tz).strftime("%H:%M")
    return NotificationEvent(
        event_type=NOTICE_EVENT, customer_code=customer_code, severity="info",
        title=f"Triggers: quiet until {until}",
        summary=(f"{CAP_PER_HOUR} cards sent this hour, the cap. New issues keep going to Issues in eSmart Eye; "
                 f"one summary follows at {until}."),
        dedup_key=f"trigger-cap:{trigger.owner_object_id}:{trigger.channel_id}:{window.isoformat()}",
        target_channel_ids=[str(trigger.channel_id)],
        payload={"card_scope": {"company": trigger.company,
                                "site_ids": None if trigger.all_sites else list(trigger.site_ids or [])},
                 "card_by": {"label": "Rule owner", "object_id": trigger.owner_object_id}})


async def fire(db: AsyncSession, row, *, now: datetime, tz: ZoneInfo, enqueue) -> int:
    """Every matching trigger's telling for one new issue; how many cards were queued. Does NOT commit.

    (a high count gap at Brighton; Amin's trigger, Notify me and #stock) -> one bell, one card ;
    (the same issue again) -> nothing ; (Amin taken off #stock's list) -> no card, a notice to Amin
    """
    customer_code = row.customer_code
    triggers = (await db.execute(select(TeamsTrigger).where(
        TeamsTrigger.customer_code == customer_code, TeamsTrigger.enabled.is_(True),
        TeamsTrigger.check_id.in_(store.checks_of_kind(row.kind) or ["-"])))).scalars().all()
    weekday = now.astimezone(tz).weekday()
    site_ids = [row.site_id] if row.site_id else None
    queued = 0
    for trigger in triggers:
        if not matches(trigger, row, local_weekday=weekday):
            continue
        # Step 1: Claim this (trigger, issue) once; a later tick, a retry or a restart stops here
        claimed = await db.scalar(pg_insert(TeamsTriggerFiring).values(
            trigger_id=trigger.id, customer_code=customer_code, advisory_id=row.id,
            owner_object_id=trigger.owner_object_id, channel_id=trigger.channel_id, bell="off", post="off",
            fired_at=now).on_conflict_do_nothing(constraint="uq_teams_trigger_firings_issue")
            .returning(TeamsTriggerFiring.id))
        if claimed is None:
            continue
        firing = await db.get(TeamsTriggerFiring, claimed)
        owner_problem = await task_delivery.check_scope(db, customer_code, trigger.owner_object_id,
                                                        company=row.company, site_ids=site_ids)
        # Step 2: Notify me, only while the owner still sees this company and site
        if trigger.notify_me:
            if owner_problem:
                firing.bell, firing.reason = "skipped", owner_problem
            else:
                check = store.check_of(trigger.check_id)
                await bell.queue(db, customer_code, object_id=trigger.owner_object_id, kind=FIRED,
                                 subject_id=f"{trigger.owner_object_id}:{row.id}",
                                 title=f"{check.name}: {row.title}",
                                 text=scope_label.text(row.company, site_ids, names=await scope_label.site_names(
                                     db, customer_code)) or "", tab="advisories", now=now)
                firing.bell = "sent"
        # Step 3: Post to Teams, after asking again whether the owner may post there
        if trigger.channel_id is not None:
            queued += await _post(db, trigger, row, firing, owner_problem, site_ids=site_ids, now=now, tz=tz,
                                  enqueue=enqueue)
    return queued


async def _post(db: AsyncSession, trigger: TeamsTrigger, row, firing: TeamsTriggerFiring, owner_problem: str | None,
                *, site_ids, now: datetime, tz: ZoneInfo, enqueue) -> int:
    """One trigger's card for one issue, or the reason it was not sent; 1 when a card was queued."""
    customer_code = row.customer_code
    problem = owner_problem or await eligibility.channel_problem(
        db, customer_code, trigger.owner_object_id, trigger.channel_id, company=row.company, site_ids=site_ids)
    # Step 1: A failed check skips the post and tells the owner the reason, not the result
    if problem:
        firing.post, firing.reason = "skipped", problem
        channel = await db.get(CustomerNotificationChannel, trigger.channel_id)
        await bell.queue(db, customer_code, object_id=trigger.owner_object_id, kind=NOT_POSTED,
                         subject_id=f"{trigger.id}:{row.id}", title="A trigger could not post to Teams",
                         text=f"{store.sentence(trigger)}: not posted to {channel.name if channel else 'its channel'}, "
                              f"because {eligibility.reason_for_owner(problem)}.", tab="routines", now=now)
        return 0
    # Step 2: One card per issue per channel, whoever sent the first
    if await _already_posted(db, trigger.channel_id, row.id):
        firing.post = "already_posted"
        return 0
    # Step 3: The owner's shared hourly cap on this channel; the fifth card brings one notice
    window = routing.window_start(now)
    sent = await _sent_this_hour(db, trigger.owner_object_id, trigger.channel_id, window)
    if sent >= CAP_PER_HOUR:
        firing.post = "held"
        return 0
    try:
        await enqueue(_card(trigger, row, customer_code))
    except Exception:
        logger.exception("triggers.post_failed trigger=%s issue=%s", trigger.id, row.id)
        firing.post, firing.reason = "skipped", "the card could not be queued"
        return 0
    firing.post = "sent"
    await db.flush()
    if sent + 1 == CAP_PER_HOUR:
        try:
            await enqueue(_notice(trigger, customer_code, window, tz))
        except Exception:
            logger.exception("triggers.notice_failed trigger=%s", trigger.id)
    return 1


async def summaries_due(db: AsyncSession, customer_code: str, *, now: datetime, tz: ZoneInfo, enqueue) -> int:
    """One card per owner and channel for the last finished hour's held issues; how many were queued.

    The outbox key is per owner, channel and hour, so a second tick queues nothing.
    """
    end = routing.window_start(now)
    start = end - routing.WINDOW
    pools = (await db.execute(select(TeamsTriggerFiring.owner_object_id, TeamsTriggerFiring.channel_id, func.count())
                              .where(TeamsTriggerFiring.customer_code == customer_code,
                                     TeamsTriggerFiring.post == "held", TeamsTriggerFiring.fired_at >= start,
                                     TeamsTriggerFiring.fired_at < end)
                              .group_by(TeamsTriggerFiring.owner_object_id, TeamsTriggerFiring.channel_id))).all()
    queued = 0
    names = await scope_label.site_names(db, customer_code)
    for owner, channel_id, held in pools:
        clock = f"{start.astimezone(tz).strftime('%H:%M')} and {end.astimezone(tz).strftime('%H:%M')}"
        # the held issues' own companies and sites, so the summary is scoped like every card
        places = (await db.execute(select(Advisory.company, Advisory.site_id).join(
            TeamsTriggerFiring, TeamsTriggerFiring.advisory_id == Advisory.id).where(
            TeamsTriggerFiring.owner_object_id == owner, TeamsTriggerFiring.channel_id == channel_id,
            TeamsTriggerFiring.post == "held", TeamsTriggerFiring.fired_at >= start,
            TeamsTriggerFiring.fired_at < end).distinct())).all()
        by_company: dict = {}
        for company, site_id in places:
            by_company.setdefault(company, set()).update({site_id} if site_id else set())
        label = "; ".join(t for t in (scope_label.text(c, sorted(s) or None, names=names)
                                      for c, s in sorted(by_company.items(), key=lambda i: i[0] or "")) if t)
        event = NotificationEvent(
            event_type=SUMMARY_EVENT, customer_code=customer_code, severity="info",
            title=f"Triggers: {held} more issue{'s' if held != 1 else ''} between {clock}",
            summary="Open Issues in eSmart Eye to see them.",
            dedup_key=f"trigger-summary:{owner}:{channel_id}:{start.isoformat()}",
            target_channel_ids=[str(channel_id)],
            payload={"card_scope": {"label": label} if label else {},
                     "card_by": {"label": "Rule owner", "object_id": owner}})
        try:
            await enqueue(event)
            queued += 1
        except Exception:
            logger.exception("triggers.summary_failed owner=%s channel=%s", owner, channel_id)
    return queued
