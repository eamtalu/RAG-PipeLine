"""Fires the tasks whose time has come (stage D, step 10). Every tick: claim the due rows, write
the ledger row first (so a crash or a second consumer never fires the same planned moment twice),
skip the ones made pointless (an advisory resolved, a delivery gone), re-run the attached
question with the owner's own access, deliver (the person's row, and the customer's channel for a
schedule aimed there), book the next firing. A task missed by more than the catch-up window is
noted, not fired. Conditions ("when fill rate drops below") are watches since step 14.
"""

from __future__ import annotations

import dataclasses
import hashlib
import inspect
import logging
import uuid
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any, Awaitable, Callable
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.persistence.models.advisory import Advisory
from app.persistence.models.analytics_at_risk import AnalyticsAtRiskDelivery
from app.persistence.models.notification import CustomerNotificationChannel
from app.persistence.models.task import TeamsTask, TeamsTaskRun
from app.persistence.repositories.customer_repository import get_customer_timezone
from app.services import access, scoped_data
from app.services.notifications import dispatcher
from app.services.notifications.events import NotificationEvent
from app.services.tasks import delivery, store
from app.services.tasks import mirror as tasks_mirror
from app.services.tasks import scope as routine_scope
from app.services.groups import store as groups_store
from app.services.groups.store import Route
from app.services.teams import bell, scope_label
from app.services.teams.mirror import ChangeTracker, MirrorWriter
from app.settings import settings

logger = logging.getLogger(__name__)

#: Runs the task's question as its owner: (task) -> {"answer": str, "blocks": [...], "withheld": bool}
RunQuery = Callable[[TeamsTask], Awaitable[dict[str, Any]]]
#: Runs a workflow routine (chunk 418, the weekly review) for one firing, handed over by the
#: consumer so this service imports nothing from the agent package:
#: (task, run_id=, company=, site_ids=, planned=, tz=) -> {"answer": str, "blocks": [...]}
RunWorkflow = Callable[..., Awaitable[dict[str, Any]]]
class RunRefused(Exception):
    """A workflow routine found that its owner may no longer have this firing's result (lost
    Ask, the site or the company): the firing is recorded as skipped with the reason, nothing
    is delivered, and the next firing is booked as usual (chunk 418)."""


class FiringPostponed(Exception):
    """A workflow routine's firing is still being run by another process: this attempt leaves
    no ledger row and books nothing, so a later tick takes the firing up again once the other
    process's claim has lapsed (chunk 418)."""


#: answer blocks that belong to the routine's owner alone and are never posted to a channel:
#: an Approve card is bound to one person (chunk 418)
PERSONAL_BLOCKS = frozenset({"approval"})


def _destinations_key(route: Route) -> str:
    """A short key of the channels a post goes to, the same for the same set in any order.

    >>> one, other = Route(channel_ids=("b", "a")), Route(channel_ids=("a", "b"))
    >>> _destinations_key(one) == _destinations_key(other)
    True
    """
    joined = ",".join(sorted(str(c) for c in route.channel_ids))
    return hashlib.sha256(joined.encode()).hexdigest()[:12]


def firing_ledger_id(task_id, planned: datetime) -> uuid.UUID:
    """The ledger row id of one firing: the routine and its planned time, the same on every
    attempt (chunk 418).

    >>> at = datetime(2026, 12, 28, 7, 0, tzinfo=timezone.utc)
    >>> firing_ledger_id(uuid.UUID(int=7), at) == firing_ledger_id(uuid.UUID(int=7), at)
    True
    """
    return uuid.uuid5(uuid.NAMESPACE_URL, f"esmart-eye:firing:{task_id}:{planned.isoformat()}")


def shared_blocks(blocks: list[dict]) -> list[dict]:
    """The blocks a channel may show: all but the owner's own cards.

    >>> shared_blocks([{"type": "text"}, {"type": "approval"}])
    [{'type': 'text'}]
    """
    return [block for block in blocks if block.get("type") not in PERSONAL_BLOCKS]


async def is_pointless(db: AsyncSession, task: TeamsTask) -> str | None:
    """Why a reminder should be skipped, from its skip_if, or None to fire it.

    (skip_if advisory a-1, resolved) -> "the advisory is resolved" ; (open) -> None ; (no skip_if) -> None
    """
    rule = task.skip_if or {}
    if rule.get("kind") == "advisory":
        try:
            key = uuid.UUID(str(rule.get("advisory_id")))
        except ValueError:
            return None
        row = await db.scalar(select(Advisory).where(Advisory.customer_code == task.customer_code, Advisory.id == key))
        if row is not None and row.status in ("resolved", "dismissed"):
            return f"the advisory is {row.status}"
        return None
    if rule.get("kind") == "delivery":
        try:
            departure = date.fromisoformat(str(rule.get("departure_date")))
        except (TypeError, ValueError):
            return None
        company = await scoped_data.company_for(db, task.customer_code)
        row = await db.scalar(select(AnalyticsAtRiskDelivery).where(
            AnalyticsAtRiskDelivery.customer_code == task.customer_code,
            AnalyticsAtRiskDelivery.delivery_number == str(rule.get("delivery_number")),
            AnalyticsAtRiskDelivery.departure_date == departure,
            # the enabled company's delivery (chunk 290): the same number of another company
            # having gone must not silence this one's reminder
            *(() if company is None else (AnalyticsAtRiskDelivery.company == company,))))
        if row is not None and row.status == "closed":
            return f"delivery {row.delivery_number} has gone"
        return None
    return None


@dataclass(frozen=True)
class Frozen:
    """The scope one run reads, decided once when it starts, or why it may not run."""

    company: str | None = None
    site_ids: tuple[str, ...] | None = None
    reason: str | None = None


async def freeze_scope(db: AsyncSession, task: TeamsTask, *, view_site_id: str | None = None,
                       is_by_hand: bool = False) -> Frozen:
    """Decide what this run may read, as its owner is now: the saved sites the owner still has,
    cut down to the view for a run by hand. Never a site outside the saved list.

    (saved Brighton + Bicester, owner lost Bicester) -> Frozen("915", ("BRI",)) ;
    (by hand from the Brighton view) -> Frozen("915", ("BRI",)) ; (by hand from London) -> ValueError ;
    (owner lost every saved site) -> Frozen(reason="its owner no longer has access to ...") ;
    (saved before scopes, by hand from Brighton) -> Frozen("915", ("BRI",))
    """
    owner = await access.access_record_for(db, task.customer_code, task.owner_object_id)
    if owner is None or not owner.is_active:
        return Frozen(reason="its owner no longer has access")
    decided = await routine_scope.for_run(db, task, owner)
    if decided.reason:
        return Frozen(reason=decided.reason)
    # Step 1: A routine saved before routines had a scope reads as its owner does; the run
    # still records the company it read and the one site it was made on, when it had one
    if decided.is_legacy:
        company = await scoped_data.company_for(db, task.customer_code)
        if not (is_by_hand and view_site_id):
            return Frozen(company, (task.site_id,) if task.site_id else None)
        # a run by hand of one stays inside the view too (chunk 312), so old and new routines
        # behave the same: one made on Brighton is not about London
        if task.site_id:
            return Frozen(company, await _in_view(db, task, (task.site_id,), view_site_id))
        if not owner.may_see(view_site_id) and owner.state("view_all_sites") != access.ALLOWED:
            raise ValueError("its owner may not see that site")
        return Frozen(company, (view_site_id,))
    sites = decided.site_ids
    # Step 2: A run by hand stays inside the view it was started from, and "All sites" means
    # all of the routine's own sites, never more
    if is_by_hand and view_site_id:
        sites = await _in_view(db, task, sites, view_site_id)
    return Frozen(task.company, sites)


async def _in_view(db: AsyncSession, task: TeamsTask, sites: tuple[str, ...], view_site_id: str) -> tuple[str, ...]:
    """The routine's sites cut down to the one site of the view, or why it is not about it.

    (("BRI", "BIC"), "BRI") -> ("BRI",) ; (("BRI",), "LON") -> ValueError "this routine is not about London; ..."
    """
    if view_site_id not in sites:
        names = await scope_label.site_names(db, task.customer_code)
        here = " or ".join([", ".join(names.get(s, s) for s in sites), scope_label.ALL_SITES])
        raise ValueError(f"this routine is not about {names.get(view_site_id, view_site_id)}; open it from {here}")
    return (view_site_id,)


async def _ask(run_query: RunQuery, task: TeamsTask, site_ids: tuple[str, ...] | None) -> dict[str, Any]:
    """Ask the routine's question inside the run's frozen sites. A runner that takes no sites (an
    older one, or a test's) is asked as before.

    (the consumer's runner, ("BRI",)) -> the answer read inside Brighton only
    """
    if "site_ids" in inspect.signature(run_query).parameters:
        return await run_query(task, site_ids=site_ids)
    return await run_query(task)


def _listed(site_ids: tuple[str, ...] | None) -> list[str] | None:
    return None if site_ids is None else list(site_ids)


def notification_for(task: TeamsTask, text: str, blocks: list[dict], *, route: Route | None = None,
                     run_id: str | None = None, label: str | None = None,
                     group_id=None, digest: str | None = None) -> NotificationEvent:
    """The channel message for a schedule aimed at a group (step 12: its group's channels).

    (schedule "Short products list" to group Stock on ch1) -> event schedule:<id>:<planned>, target ch1
    """
    return NotificationEvent(
        event_type="schedule", customer_code=task.customer_code, severity="info",
        # the card names the company and sites its figures are about (chunk 298), from the run's
        # own scope and never from what anybody has selected
        title=f"{task.title} · {label}" if label else task.title,
        summary=text[:2000] or None,
        # chunk 418: the result's fingerprint is part of the key, so an attempt that made another
        # result queues its own post instead of finding the dead attempt's
        dedup_key=(f"task:{task.id}:{task.next_fire_at.isoformat() if task.next_fire_at else ''}"
                   + (f":{digest[:16]}" if digest else "")
                   # and where it goes, one channel and its group per post: the same post of the
                   # same result is queued once per channel, whatever list it was part of
                   + (f":{_destinations_key(route)}:{group_id or '-'}"
                      if digest and route is not None else "")),
        target_channel_ids=list(route.channel_ids) if route is not None else None,
        # chunk 275: the run it reports, so the card waits until that run is mirrored
        # chunk 418: the group it was queued for, so the send guard checks that one, never the
        # routine's target as edited since
        payload={"task_id": str(task.id), "run_id": run_id, "owner_object_id": task.owner_object_id,
                 "group_id": str(group_id) if group_id else None, "result_digest": digest,
                 "show_as": task.show_as, "scope_label": label,
                 "blocks": blocks[:4], "site_id": task.site_id,
                 "groups": list(route.group_names) if route is not None else [],
                 # chunk 306b: the run's own scope (never anyone's selection) and its owner by name
                 "card_scope": {"label": label} if label else {},
                 "card_by": {"label": "Rule owner", "object_id": task.owner_object_id}},
    )


async def fire(db: AsyncSession, task: TeamsTask, *, now: datetime, tz: ZoneInfo, run_query: RunQuery | None,
               enqueue, catch_up: timedelta, run_workflow: RunWorkflow | None = None) -> TeamsTaskRun | None:
    """Fire one due task: the ledger row, the skip check, the question, the delivery, the rebooking;
    None when a workflow routine's firing is still running elsewhere and was left due."""
    planned = task.next_fire_at or now
    # the posts this attempt queues, by key; the firing's other unsent posts are withheld at the
    # end of the attempt, whatever it ended in (chunk 418)
    queued: set[str] = set()
    # the ledger row's id is the firing's own (chunk 418), so an attempt after a crash has the
    # same id a post queued by the crashed attempt already names, and that post can still go
    run = TeamsTaskRun(id=firing_ledger_id(task.id, planned), task_id=task.id,
                       customer_code=task.customer_code, planned_at=planned,
                       started_at=now, trigger="time")
    db.add(run)
    await db.flush()  # the unique (task, planned) row is the lock against a second firing
    try:
        # Step 1: A firing far past its time is a miss, not a late message, so a Monday restart
        # never sends Friday's list
        if now - planned > catch_up:
            run.outcome, run.text = "missed", f"missed by {int((now - planned).total_seconds() // 3600)} h"
        else:
            # Step 1a: Decide once what this run may read and write it on the run, so the
            # result is labelled and its delivery checked with what it actually read
            frozen = await freeze_scope(db, task)
            run.company, run.site_ids = frozen.company, _listed(frozen.site_ids)
            reason = await is_pointless(db, task) or frozen.reason
            if reason:
                run.outcome, run.text = "skipped", f"skipped: {reason}"
            else:
                text, blocks = task.note or "", []
                # Step 1b (chunk 418): a workflow routine runs its workflow on the frozen scope
                # and delivers its brief at once; its Approve cards wait for their person
                if (task.source or {}).get("workflow") and run_workflow is not None:
                    answer = await run_workflow(task, run_id=str(run.id), company=run.company,
                                                site_ids=frozen.site_ids, planned=planned, tz=tz,
                                                now=now)
                    text = str(answer.get("answer") or "")
                    blocks = list(answer.get("blocks") or [])
                elif task.query_text and run_query is not None:
                    answer = await _ask(run_query, task, frozen.site_ids)
                    text = str(answer.get("answer") or "")
                    blocks = list(answer.get("blocks") or [])
                    run.trace_id = answer.get("trace_id")
                run.outcome, run.text, run.blocks = "sent", text, blocks
                # Step 1a (chunk 306c): a schedule with Post to Teams goes to its one chosen channel,
                # after asking again whether the owner may post the run's scope there
                if task.kind == "schedule" and task.target_channel_id is not None and enqueue is not None:
                    await _post_to_channel(db, task, run, text, shared_blocks(blocks), now=now,
                                           enqueue=enqueue, queued=queued)
                # Step 1b: A schedule aimed at a group goes to that group's channels; a group
                # that is gone or switched off means nothing is posted (the ledger still says sent)
                elif task.kind == "schedule" and task.target == "channel" and enqueue is not None:
                    # Step 1c: The destination is checked apart from the owner and the scope
                    # (chunk 298): the group must still be approved for the run's company and
                    # cover every site it read. Otherwise nothing is posted, the output is
                    # discarded and the owner is told. The dispatcher checks once more at sending.
                    # (chunk 418, plan test 20): an owner who lost the run's scope loses the
                    # result; a group that no longer takes it only loses this post
                    owner_refusal = await delivery.check_owner(db, run, task)
                    post_refusal = None if owner_refusal else await delivery.post_refusal(db, run, task)
                    route = await groups_store.group_route(db, task.customer_code, task.target_group_id)
                    if owner_refusal:
                        await delivery.discard(db, run, task, owner_refusal, now=now)
                    elif post_refusal:
                        await delivery.not_posted(db, run, task, post_refusal, now=now)
                    elif route.channel_ids:
                        label = scope_label.text(run.company, run.site_ids,
                                                 names=await scope_label.site_names(db, task.customer_code))
                        # chunk 418: one post per channel, so a retry adds only the channels it
                        # lacks and withholds what a dead attempt queued elsewhere
                        await _queue_posts(enqueue, queued, [
                            notification_for(task, text, shared_blocks(blocks),
                                             route=dataclasses.replace(route, channel_ids=(channel,)),
                                             run_id=str(run.id), group_id=task.target_group_id,
                                             digest=delivery.result_digest(run), label=label)
                            for channel in route.channel_ids])
    except FiringPostponed as exc:
        # nothing of this attempt is kept: the firing stays due and a later tick runs it
        logger.info("task %s firing postponed: %s", task.id, exc)
        await db.delete(run)
        await db.flush()
        return None
    except RunRefused as exc:
        run.outcome, run.text, run.blocks = "skipped", f"skipped: {exc}", None
    except Exception as exc:  # noqa: BLE001 - the ledger keeps the reason
        logger.exception("task %s failed to fire", task.id)
        run.outcome, run.error = "failed", f"{type(exc).__name__}: {exc}"[:2000]
    run.finished_at = datetime.now(timezone.utc)
    # Step 1d (chunk 418): make the firing's unsent posts exactly this attempt's, also when it
    # queued none (Results only now, skipped, failed): a post a dead attempt queued never goes out
    # beside them or instead of them
    if task.kind == "schedule":
        await dispatcher.supersede(f"task:{task.id}:{planned.isoformat()}:", queued)
    task.last_result = _last_result(run, now)
    # chunk 418: a workflow routine's brief is shown only in Results, where its owner's access is
    # checked at every reading; the routine's own preview says where it is, never its figures
    if (task.source or {}).get("workflow") and run.outcome == "sent":
        task.last_result = {**task.last_result, "text": "Ready in Results."}
    # Step 2: Book the next firing from the planned time, not from now, so a late tick does not
    # drift the clock
    store.advance(task, fired_at=planned if planned > now - catch_up else now, tz=tz)
    # Step 3: Count failures in a row; at the limit the routine pauses itself and says why,
    # otherwise a broken question would fail at every firing for ever with nobody told
    had_reason = task.pause_reason is not None
    _count_failure(task, run, now=now)
    # Step 4: Tell the owner under their Teams bell when they asked for it: that it has run,
    # or that it paused itself. Written with the run, so it is queued exactly once.
    await _ring(db, task, run, has_just_paused=not had_reason and task.pause_reason is not None,
                now=now)
    await db.flush()
    return run


async def _post_to_channel(db: AsyncSession, task: TeamsTask, run: TeamsTaskRun, text: str, blocks: list, *,
                           now: datetime, enqueue, queued: set[str] | None = None) -> None:
    """Post one run to the routine's chosen channel, or say why not without the result (chunk 306c).

    The owner losing the run's scope throws the result away, as a group post does; a channel the owner
    may no longer post to keeps the result in Results and only skips the post.
    """
    from app.services.triggers import eligibility

    # Step 1: The owner first: without the run's scope the result is not theirs to keep or send
    refusal = await delivery.check_owner(db, run, task)
    if refusal:
        await delivery.discard(db, run, task, refusal, now=now)
        return
    # Step 2: The channel: the owner's posting rights and its scope, right before sending
    problem = await eligibility.channel_problem(db, task.customer_code, task.owner_object_id,
                                                task.target_channel_id, company=run.company, site_ids=run.site_ids)
    if problem:
        channel = await db.get(CustomerNotificationChannel, task.target_channel_id)
        await bell.queue(db, task.customer_code, object_id=task.owner_object_id, kind=delivery.NOT_DELIVERED,
                         subject_id=f"post:{run.id}", title=f"{task.title}: not posted to Teams",
                         text=f"Not posted to {channel.name if channel else 'its channel'}, because "
                              f"{eligibility.reason_for_owner(problem)}. The result is in Results.",
                         tab="routines", now=now)
        return
    label = scope_label.text(run.company, run.site_ids, names=await scope_label.site_names(db, task.customer_code))
    await _queue_posts(enqueue, queued if queued is not None else set(), [notification_for(
        task, text, blocks, route=Route(channel_ids=(str(task.target_channel_id),)),
        run_id=str(run.id), label=label, digest=delivery.result_digest(run))])


async def _queue_posts(enqueue, queued: set[str], events: list[NotificationEvent]) -> None:
    """Queue this attempt's posts of a firing and note their keys in `queued`, so the end of the
    attempt can withhold every other unsent post of the firing (chunk 418).

    (#a and #b) -> both queued, both keys noted
    """
    for event in events:
        queued.add(event.dedup_key)
        await enqueue(event)


async def _ring(db: AsyncSession, task: TeamsTask, run: TeamsTaskRun, *, has_just_paused: bool,
                now: datetime) -> None:
    """Queue the bell for a routine's owner, when the routine is theirs to be told about.

    (ticked, it ran) -> "Open picks" with the answer's first line ; (a reminder is due) -> its
    title and note as "reminder_due" ; (it paused itself) -> the reason ; (not ticked) -> nothing

    The bell is the owner's own choice and independent of where the result goes: a routine
    can post its result to a group's channel and ring its owner's bell as well.
    """
    if not task.notify_bell:
        return
    if has_just_paused:
        await bell.queue(db, task.customer_code, object_id=task.owner_object_id, kind="routine_paused",
                         subject_id=str(run.id), title=task.title, text=task.pause_reason or "",
                         tab="routines", now=now)
    elif run.outcome == "sent":
        # a plain reminder did not run anything, so the bell says it is due, not that it ran
        is_plain_reminder = task.kind == "reminder" and not task.query_text
        await bell.queue(db, task.customer_code, object_id=task.owner_object_id,
                         kind="reminder_due" if is_plain_reminder else "routine_ran",
                         subject_id=str(run.id), title=task.title, text=run.text or "", tab="routines",
                         now=now)


def _count_failure(task: TeamsTask, run: TeamsTaskRun, *, now: datetime) -> None:
    """Keep the count of failed runs in a row, and pause the routine when it reaches the limit.

    (2 failed, this one failed, limit 3) -> paused with the reason ; (this one sent) -> count 0 ;
    (a missed or skipped run) -> the count is left as it is
    """
    if run.outcome == "sent":
        task.failed_in_a_row = 0
        return
    if run.outcome != "failed":
        return
    task.failed_in_a_row = (task.failed_in_a_row or 0) + 1
    limit = settings.teams_tasks_pause_after_failures
    if task.failed_in_a_row >= limit and task.status == "active":
        why = (run.error or "").split(": ", 1)[-1] or "the run failed"
        store.pause_by_system(task, f"Paused after {limit} failed runs in a row: {why}", now=now)


def _last_result(run: TeamsTaskRun, now: datetime) -> dict[str, Any]:
    return {"at": now.isoformat(), "outcome": run.outcome, "text": run.text, "blocks": run.blocks or [],
            "error": run.error, "trigger": run.trigger, "note": run.note, "by_name": run.by_name}


async def run_by_hand(db: AsyncSession, task: TeamsTask, *, actor_object_id: str, actor_name: str | None,
                      now: datetime, run_query: RunQuery | None,
                      view_site_id: str | None = None) -> TeamsTaskRun:
    """Run a routine now because the person asked (step 15): the ledger row says so, the question
    is answered as the owner, the clock is left alone (the next planned run still comes), and
    nothing is posted to a channel (the answer is theirs to read here).

    (check "short products today") -> run(trigger hand, outcome sent, the answer) ; (an action) -> run with its note

    The run reads the routine's saved sites cut down to the view it was started from (chunk
    297): `view_site_id` is that view's site, None for All sites. ValueError when the routine is
    not about that site, or may not run at all.
    """
    frozen = await freeze_scope(db, task, view_site_id=view_site_id, is_by_hand=True)
    if frozen.reason:
        raise ValueError(f"this routine cannot run: {frozen.reason}")
    run = TeamsTaskRun(id=uuid.uuid4(), task_id=task.id, customer_code=task.customer_code, planned_at=now,
                       started_at=now, trigger="hand", by_object_id=actor_object_id, by_name=actor_name,
                       company=frozen.company, site_ids=_listed(frozen.site_ids))
    db.add(run)
    await db.flush()
    try:
        text, blocks = task.note or "", []
        if task.query_text:
            if run_query is None:
                raise RuntimeError("no question runner is wired here")
            answer = await _ask(run_query, task, frozen.site_ids)
            text = str(answer.get("answer") or "")
            blocks = list(answer.get("blocks") or [])
            run.trace_id = answer.get("trace_id")
        run.outcome, run.text, run.blocks = "sent", text, blocks
    except Exception as exc:  # noqa: BLE001 - the ledger keeps the reason
        logger.exception("task %s failed to run by hand", task.id)
        run.outcome, run.error = "failed", f"{type(exc).__name__}: {exc}"[:2000]
    run.finished_at = datetime.now(timezone.utc)
    task.last_result, task.updated_at = _last_result(run, now), now
    await db.flush()
    return run


async def complete(db: AsyncSession, task: TeamsTask, *, actor_object_id: str, actor_name: str | None,
                   outcome: str, note: str | None, now: datetime) -> TeamsTaskRun:
    """Record the person's own outcome of a routine (step 15): done or skipped, with their note.
    A one-off is finished by it; a repeating routine keeps its clock, the run is just logged.

    (once action, "done", "moved Dan to Route 14") -> run(trigger tick, done) and the task done ;
    (weekday check, "skipped", "bank holiday") -> run logged, the task still active
    """
    if outcome not in ("done", "skipped"):
        raise ValueError("outcome must be done or skipped")
    run = TeamsTaskRun(id=uuid.uuid4(), task_id=task.id, customer_code=task.customer_code, planned_at=now,
                       started_at=now, finished_at=now, trigger="tick", by_object_id=actor_object_id,
                       by_name=actor_name, outcome=outcome, text=(note or "").strip() or None, note=(note or "").strip() or None)
    db.add(run)
    task.last_result, task.updated_at = _last_result(run, now), now
    if task.when.get("kind") != "recurring":
        task.status, task.done_at, task.next_fire_at = "done", now, None
    await db.flush()
    return run


async def purge_once(*, retention_days: int, session_factory=None, now: datetime | None = None) -> int:
    """Drop the runs older than the retention (step 15); how many went."""
    from app.config.database import async_session

    factory = session_factory or async_session
    now = now or datetime.now(timezone.utc)
    async with factory() as db:
        gone = await store.purge_runs_before(db, now - timedelta(days=retention_days))
        await db.commit()
    return gone


async def tick(mirror: MirrorWriter | None, *, run_query: RunQuery | None, enqueue=None,
               run_workflow: RunWorkflow | None = None,
               tracker: ChangeTracker | None = None,
               catch_up_hours: float = 6.0, session_factory=None, now: datetime | None = None,
               only: list[str] | None = None) -> dict[str, int]:
    """One tick: everything due, then the rows of the owners touched. Fired runs per customer."""
    from app.config.database import async_session
    from app.persistence.repositories.teams_repository import TeamsBindingRepository

    factory = session_factory or async_session
    now = now or datetime.now(timezone.utc)
    fired: dict[str, int] = {}
    touched: set[tuple[str, str]] = set()
    async with factory() as db:
        codes = list(only) if only is not None else sorted(
            {b.customer_code for b in await TeamsBindingRepository(db).list_all() if b.enabled})
        # Step 1: Claim and fire inside one transaction per task, so a crash mid-way leaves the
        # ledger row and the unique constraint refuses a second attempt at that planned time
        for task in await store.claim_due(db, now=now):
            if task.customer_code not in codes:
                continue
            # A person who no longer has access gets no answers: their routine is paused once,
            # not left firing a refusal at every planned time
            owner = await access.access_record_for(db, task.customer_code, task.owner_object_id)
            if owner is None or not owner.is_active:
                store.pause_by_system(
                    task, f"Paused: {task.owner_name or 'its owner'} no longer has access", now=now)
                touched.add((task.customer_code, task.owner_object_id))
                continue
            tz = ZoneInfo(await get_customer_timezone(db, task.customer_code))
            fired_run = await fire(db, task, now=now, tz=tz, run_query=run_query, enqueue=enqueue,
                                   catch_up=timedelta(hours=catch_up_hours), run_workflow=run_workflow)
            if fired_run is None:
                continue
            fired[task.customer_code] = fired.get(task.customer_code, 0) + 1
            touched.add((task.customer_code, task.owner_object_id))
        await db.commit()
        if mirror is not None:
            for code, owner in sorted(touched):
                try:
                    await tasks_mirror.mirror_user(db, mirror, code, owner, tracker=tracker, now=now)
                except Exception:
                    logger.exception("tasks of %s not mirrored after firing", owner)
    return fired
