"""The checks made again before a routine's result is delivered or opened (chunk 298).

A result is made inside the scope its run was allowed to read. Between that moment and its
delivery (at once, after the owner's quiet hours, or after a channel's retries) the owner's
access or the channel's group can change. Nothing is delivered on a permission that no longer
holds: the owner must still have the run's company and every one of its sites, and a channel's
group must still be switched on and cover them. When the owner's check fails the output is
discarded and the owner is told, with the scope's label and the reason and none of the figures.
When only the destination fails (a group narrowed or switched off, a channel the owner may no
longer post to), only that post is withheld: the owner's own copy stays in Results and the owner
is told why it was not posted (plan test 20, chunk 418). Used by the
runner (before a post is queued), the bell and the channel dispatcher (before a delivery), the
routines mirror (before a result is shown) and commands.py (before a destination is saved).
"""

from __future__ import annotations

import hashlib
import json
import uuid
from datetime import datetime

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from app.persistence.models.task import TeamsTask, TeamsTaskRun
from app.persistence.models.teams_notification import TeamsNotification
from app.persistence.models.watch import Watch, WatchEvent
from app.services import access, scoped_data
from app.services.groups import store as groups_store
from app.services.notifications import dispatcher
from app.services.teams import bell, scope_label
from app.services.teams.signal_release import RUN_KINDS, WATCH_KINDS

#: The bell notice an owner gets when a result was made and then not delivered.
NOT_DELIVERED = "routine_not_delivered"
#: The bell kinds that carry a result's words and so must be checked again before they are sent.
CARRIES_RESULT = ("routine_ran", "reminder_due")


def _names_of(site_ids, names: dict[str, str]) -> str:
    return ", ".join(names.get(s, s) for s in site_ids)


async def check_scope(db: AsyncSession, customer_code: str, object_id: str, *, company: str | None,
                      site_ids) -> str | None:
    """Why a person may no longer be shown something made for `company` and `site_ids`, or None.

    (Sam has Brighton, the thing is about Brighton) -> None ; (about Brighton and Bicester, Sam
    lost Bicester) -> "your access to Bicester changed" ; (920 is in use, the thing is 915's) ->
    "company 915 is not the company in use now" ; (Sam was switched off) -> "you no longer have access"
    """
    record = await access.access_record_for(db, customer_code, object_id)
    if record is None or not record.is_active:
        return "you no longer have access"
    # Step 1: Never across companies: what was made in one company is shown only while that
    # company is the one in use
    if company is not None and company != await scoped_data.company_for(db, customer_code):
        return f"company {company} is not the company in use now"
    # Step 2: Every site the thing is about, not just one of them, because its figures are a
    # whole that cannot be cut down after the fact
    if site_ids is None or record.all_sites:
        return None
    lost = [s for s in site_ids if s not in record.site_ids]
    if lost:
        return f"your access to {_names_of(lost, await scope_label.site_names(db, customer_code))} changed"
    return None


async def check_owner(db: AsyncSession, run: TeamsTaskRun, task: TeamsTask) -> str | None:
    """Why this run's result may no longer go to its owner, or None when it still may.

    (a run for Brighton, its owner still has Brighton) -> None ; (a weekly review whose owner
    lost Ask at Brighton since it ran) -> "its owner may no longer ask about BRI"
    """
    reason = await check_scope(db, task.customer_code, task.owner_object_id, company=run.company,
                               site_ids=run.site_ids)
    if reason or not (task.source or {}).get("workflow"):
        return reason
    # a workflow routine (chunk 418) answers as its owner asks: Ask must still hold at every
    # site of the run, and the run's company must still be enabled, until the moment it is shown
    for site in run.site_ids or ([task.site_id] if task.site_id else []):
        reason = await owner_refusal(db, task.customer_code, task.owner_object_id, site=site,
                                     company=run.company)
        if reason:
            return reason
    return None


def result_digest(run: TeamsTaskRun) -> str:
    """The fingerprint of the result a run holds: its scope, text and blocks (chunk 418).

    >>> from types import SimpleNamespace
    >>> a = SimpleNamespace(company="701", site_ids=["BRI"], text="Stock: 90%", blocks=[])
    >>> result_digest(a) == result_digest(SimpleNamespace(**{**vars(a), "site_ids": ["BRI", "LON"]}))
    False
    """
    text = json.dumps({"company": run.company, "site_ids": run.site_ids, "text": run.text,
                       "blocks": run.blocks}, sort_keys=True, default=str)
    return hashlib.sha256(text.encode()).hexdigest()


async def owner_refusal(db: AsyncSession, customer_code: str, object_id: str, *, site: str,
                        company: str | None) -> str | None:
    """Why a workflow routine's owner may no longer have its result, or None: an active record,
    Ask at the site, and the run's company still enabled.

    (Sam, supervisor of Brighton with Ask) -> None ; (Sam lost Ask) -> "its owner may no longer
    ask about BRI" ; (company 701 disabled) -> "company 701 is no longer enabled"
    """
    record = await access.access_record_for(db, customer_code, object_id)
    if record is None or not record.is_active:
        return "its owner no longer has access"
    if not access.decide(record, "ask", site).is_allowed:
        return f"its owner may no longer ask about {site}"
    if company is not None:
        enabled, _recorded = await access.company_census(db, customer_code)
        if company not in enabled:
            return f"company {company} is no longer enabled"
    return None


async def check_destination(db: AsyncSession, customer_code: str, *, company: str | None, site_ids,
                            group_id) -> str | None:
    """Why a group may not receive something made for `company` and `site_ids`, or None.

    (a group for 915, Brighton; a result of 915, Brighton) -> None ; (the result is about
    Brighton and London) -> "the group Stock alerts does not cover London" ; (the group was
    switched off) -> "its group is switched off or gone"
    """
    view = next((v for v in await groups_store.list_groups(db, customer_code, include_disabled=False)
                 if str(v.group.id) == str(group_id)), None)
    if view is None:
        return "its group is switched off or gone"
    name = view.group.name
    # Step 1: A group is approved for one company; one with none set approves no company's
    # figures. Something that names no company itself (a data space with no company recorded)
    # is checked by its sites alone, as it always was
    if company is not None:
        if view.group.company is None:
            return f"the group {name} has no company set"
        if view.group.company != company:
            return f"the group {name} is for company {view.group.company}, not {company}"
    # Step 2: And for its sites: a Brighton channel never receives London figures, whoever owns
    # the routine
    sites = view.sites
    if sites.all_sites:
        return None
    wanted = list(site_ids) if site_ids is not None else None
    if wanted is None:
        return f"the group {name} does not cover every site"
    outside = [s for s in wanted if s not in sites.site_ids]
    if outside:
        return f"the group {name} does not cover {_names_of(outside, await scope_label.site_names(db, customer_code))}"
    return None


async def check_post(db: AsyncSession, run: TeamsTaskRun, task: TeamsTask) -> str | None:
    """Why this run's result may not be posted to its routine's group, or None: the owner must
    still have the run's scope, and the group must cover it.

    (owner lost Bicester) -> "your access to Bicester changed" ; (group narrowed to Brighton,
    the run read Brighton and Bicester) -> "the group ... does not cover Bicester"
    """
    return (await check_owner(db, run, task)
            or await check_destination(db, task.customer_code, company=run.company, site_ids=run.site_ids,
                                       group_id=task.target_group_id))


async def discard(db: AsyncSession, run: TeamsTaskRun, task: TeamsTask, reason: str, *,
                  now: datetime, should_notify: bool = True) -> None:
    """Throw a result away because it may no longer be delivered, and tell its owner once. The
    run keeps no figures; the notice names the scope and the reason and nothing else. Does NOT commit.

    (a result for Brighton whose owner lost Brighton) -> the run says "not delivered: ...", one
    "routine_not_delivered" bell row, the "routine_ran" row for it closed
    """
    label = scope_label.text(run.company, run.site_ids, names=await scope_label.site_names(db, task.customer_code))
    # Step 1: Remove the figures from the run, so that neither the history nor a later retry
    # can show or send what was made on the old permission
    run.outcome, run.text, run.blocks = "skipped", f"not delivered: {reason}", None
    task.last_result = {**(task.last_result or {}), "outcome": "skipped", "text": run.text}
    # Step 2: Close the bell row that carries the answer's first line, if it has not gone yet
    await db.execute(update(TeamsNotification).where(
        TeamsNotification.kind.in_(CARRIES_RESULT), TeamsNotification.subject_id == str(run.id),
        TeamsNotification.status.in_(("queued", "awaiting_source")),
    ).values(status="skipped", text="", error=f"not delivered: {reason}"[:300]))
    # Step 3: One notice for the owner, unique per run, so a retry tells them nothing twice
    # (the bell's own delivery turns the row it holds into the notice instead)
    if not should_notify:
        await db.flush()
        return
    await bell.queue(db, task.customer_code, object_id=task.owner_object_id, kind=NOT_DELIVERED,
                     subject_id=str(run.id), title=task.title,
                     text=" · ".join(part for part in (label, f"not delivered: {reason}") if part),
                     tab="routines", now=now)
    await db.flush()


async def _run_of(db: AsyncSession, subject_id: str) -> tuple[TeamsTaskRun, TeamsTask] | None:
    try:
        run = await db.get(TeamsTaskRun, uuid.UUID(str(subject_id)))
    except ValueError:
        return None
    task = await db.get(TeamsTask, run.task_id) if run is not None else None
    return (run, task) if run is not None and task is not None else None


async def for_bell(db: AsyncSession, row: TeamsNotification, *, now: datetime) -> dict | None:
    """What is handed to the Teams bell for one queued row, checked again at this moment: the
    words with the scope's label in front and the result they open. A result whose owner lost its
    scope while the row waited becomes the "not delivered" notice; a watch alert in that state
    is not sent at all (None). An unscoped row (a welcome) goes as it is.

    (routine_ran for a Brighton run, owner still has Brighton) -> {"text": "Company 915 ·
    Brighton · 42 short", "subject_id": run id, ...} ; (owner lost Brighton) -> the notice
    """
    label, text, kind = None, row.text, row.kind
    names = await scope_label.site_names(db, row.customer_code)
    if row.kind in RUN_KINDS or row.kind == NOT_DELIVERED:
        found = await _run_of(db, row.subject_id)
        if found is not None:
            run, task = found
            label = scope_label.text(run.company, run.site_ids, names=names)
            # Step 1: A result's words are checked against the run's own scope once more, because
            # the row may have waited through a night of quiet hours since they were written
            reason = await check_owner(db, run, task) if row.kind in CARRIES_RESULT else None
            if reason:
                # this row becomes the notice itself, so the owner is told exactly once
                row.kind = kind = NOT_DELIVERED
                row.text = text = f"not delivered: {reason}"
                await discard(db, run, task, reason, now=now, should_notify=False)
    elif row.kind in WATCH_KINDS:
        watch = await _watch_of(db, row.subject_id)
        if watch is not None:
            label = scope_label.text(watch.company, [watch.site_id] if watch.site_id else None, names=names)
            # Step 2: A watch alert about a site its owner lost is simply not sent
            if await check_scope(db, row.customer_code, watch.owner_object_id, company=watch.company,
                                 site_ids=[watch.site_id] if watch.site_id else None):
                return None
    already = bool(label) and text.startswith(label)
    return {"kind": kind, "title": row.title, "tab": row.tab, "subject_id": row.subject_id, "scope_label": label,
            "text": text if already or not label else f"{label} · {text}"[:bell.PREVIEW_CHARS + len(label) + 3]}


async def _watch_of(db: AsyncSession, subject_id: str) -> Watch | None:
    try:
        event = await db.get(WatchEvent, uuid.UUID(str(subject_id)))
    except ValueError:
        return None
    return await db.get(Watch, event.watch_id) if event is not None else None


async def guard_card(db: AsyncSession, event_row, channel_row=None) -> str | None:
    """Why a channel card for a routine's run must not be sent now, or None. Registered with the
    channel dispatcher and asked at every send attempt, for the very channel this delivery goes
    to (`channel_row`) and the group it was queued for, never the routine's current target.

    (the owner lost a site of the run) -> the reason, and the result is discarded ; (a group or
    a chosen channel that no longer takes the run) -> the reason, the post alone is withheld and
    the owner told, their own copy kept ; (all still holds) -> None
    """
    payload = dict(getattr(event_row, "payload", None) or {})
    found = await _run_of(db, str(payload.get("run_id") or ""))
    if found is None:
        # chunk 418: a post whose run is gone (purged, or never kept) has nothing left to vouch
        # for it: no owner, channel or result check could pass, so it is not sent
        return "its result is no longer kept"
    run, task = found
    if run.outcome != "sent":
        return run.text or "the result was not delivered"
    # Step 0 (chunk 418): the card must carry the very result now on its run; a card queued by
    # an attempt that died, whose run was made again with another result, is never sent
    if payload.get("result_digest") and payload["result_digest"] != result_digest(run):
        return "the result was made again since this post was queued"
    now = datetime.now(run.started_at.tzinfo)
    # Step 1: The owner first: without the run's scope the result is not theirs to keep or send.
    reason = await check_owner(db, run, task)
    if reason:
        await discard(db, run, task, reason, now=now)
        return reason
    # Step 2: Then the destination this delivery is for: its group as it was when queued, and
    # its own channel; a failure here withholds this post only.
    reason = await delivery_refusal(db, run, task, group_id=payload.get("group_id"),
                                    channel_row=channel_row)
    if reason:
        await not_posted(db, run, task, reason, now=now)
    return reason


async def delivery_refusal(db: AsyncSession, run: TeamsTaskRun, task: TeamsTask, *,
                           group_id, channel_row) -> str | None:
    """Why this one delivery may not be sent now, or None: a group post needs its group still on,
    still covering the run and still holding this channel; a direct post needs its owner still
    allowed to post the run to this channel.

    (queued for the Stock group, #stock still in it) -> None ; (#stock left the group) -> "the
    channel is no longer in its group" ; (direct to #stock, the owner lost posting) -> the reason
    """
    from app.services.triggers import eligibility

    if group_id:
        reason = await check_destination(db, task.customer_code, company=run.company,
                                         site_ids=run.site_ids, group_id=group_id)
        if reason:
            return reason
        route = await groups_store.group_route(db, task.customer_code, group_id)
        if channel_row is None:
            return None
        if str(channel_row.id) not in set(route.channel_ids):
            return "the channel is no longer in its group"
        # the channel itself must still cover the run too, whatever its group says
        problem = await eligibility.channel_scope_problem(
            db, task.customer_code, channel_row.id, company=run.company, site_ids=run.site_ids)
        return eligibility.reason_for_owner(problem) if problem else None
    if channel_row is None:
        return None
    problem = await eligibility.channel_problem(
        db, task.customer_code, task.owner_object_id, channel_row.id, company=run.company,
        site_ids=run.site_ids)
    return eligibility.reason_for_owner(problem) if problem else None


async def post_refusal(db: AsyncSession, run: TeamsTaskRun, task: TeamsTask) -> str | None:
    """Why the routine's own destination may not take this run now, or None: its chosen channel
    for a direct post, else its group.

    (a direct #stock post, the owner may still post the run there) -> None ; (the group was
    narrowed to Brighton, the run read Brighton and Bicester) -> "the group ... does not cover ..."
    """
    from app.services.triggers import eligibility

    if task.target_channel_id is not None:
        problem = await eligibility.channel_problem(
            db, task.customer_code, task.owner_object_id, task.target_channel_id,
            company=run.company, site_ids=run.site_ids)
        return eligibility.reason_for_owner(problem) if problem else None
    return await check_destination(db, task.customer_code, company=run.company,
                                   site_ids=run.site_ids, group_id=task.target_group_id)


async def not_posted(db: AsyncSession, run: TeamsTaskRun, task: TeamsTask, reason: str, *,
                     now: datetime) -> None:
    """Tell the owner once that this run was not posted, and why; their own copy stays. Does NOT
    commit. (a narrowed group) -> one bell row "<title>: not posted to Teams" for the run"""
    await bell.queue(db, task.customer_code, object_id=task.owner_object_id, kind=NOT_DELIVERED,
                     subject_id=f"post:{run.id}", title=f"{task.title}: not posted to Teams",
                     text=f"Not posted, because {reason}. The result is in Results.",
                     tab="routines", now=now)
    await db.flush()


async def withheld_reason(db: AsyncSession, run: TeamsTaskRun, task: TeamsTask, names: dict[str, str]) -> str | None:
    """Why a result is listed without its figures for its owner now, in words for the page, or None.

    (a Brighton result, its owner lost Brighton) -> "You no longer have access to Company 915 ·
    Brighton, so this result is not shown."
    """
    if run.company is None and run.site_ids is None:
        return None
    if await check_owner(db, run, task) is None:
        return None
    label = scope_label.text(run.company, run.site_ids, names=names) or "its data"
    return f"You no longer have access to {label}, so this result is not shown."


__all__ = ["CARRIES_RESULT", "NOT_DELIVERED", "check_destination", "check_owner", "check_post", "check_scope",
           "delivery_refusal", "discard", "result_digest", "for_bell", "guard_card", "not_posted",
           "owner_refusal",
           "post_refusal", "withheld_reason"]

# the channel dispatcher asks this module again at the moment a routine's card would be sent
dispatcher.SEND_GUARDS["schedule"] = guard_card
