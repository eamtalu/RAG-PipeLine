"""The teams_tasks table (stage D, step 10): making a task, listing a person's, claiming the ones
due, moving one on after a firing, and the changes a person makes (pause, resume, run now, done,
stop, delete, edit). Used by runner.py, commands.py and mirror.py.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from collections.abc import Mapping
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import func, delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.persistence.models.task import SHOW_AS, TARGETS, TASK_KINDS, TeamsTask, TeamsTaskRun
from app.services.tasks import specs
from app.services.teams import scope_label

ACTIONS = ("pause", "resume", "run_now", "done", "skip", "stop", "delete", "edit", "plan_again", "copy", "repeat")
#: The actions the store applies to the row itself; run_now, done, skip, plan_again and copy are
#: handled by the runner and commands.py (they write a ledger row or make a new task)
ROW_ACTIONS = ("pause", "resume", "stop", "delete", "edit", "repeat")
EDITABLE = ("title", "note", "when", "query_text", "skip_if", "target", "show_as", "until", "site_id", "target_group_id",
            "notify_bell", "target_channel_id")


async def create(db: AsyncSession, customer_code: str, *, owner_object_id: str, owner_name: str | None,
                 kind: str, title: str, when: dict[str, Any], tz: ZoneInfo, now: datetime,
                 note: str | None = None, site_id: str | None = None, query_text: str | None = None,
                 skip_if: dict | None = None, target: str = "me", show_as: str = "table",
                 until: datetime | None = None, created_via: str = "tab", source: dict | None = None,
                 target_group_id=None, notify_bell: bool = True, company: str | None = None,
                 target_channel_id=None,
                 site_ids: list[str] | None = None) -> TeamsTask:
    """A new task with its first firing booked; ValueError for a spec or field that is wrong.
    `company` and `site_ids` are the scope it is saved with (chunk 296, `scope.saved_for`).

    (reminder "Check the 9 short lines", once 17:45) -> TeamsTask(next_fire_at 17:45 UTC)
    """
    # Step 1: Refuse a task that could never fire or names a target that does not exist, so the
    # tab never lists something the loop will ignore
    if kind not in TASK_KINDS:
        raise ValueError("kind must be reminder or schedule")
    if not title.strip():
        raise ValueError("a task needs a title")
    if target not in TARGETS or show_as not in SHOW_AS:
        raise ValueError("target must be me or channel; show_as table, chart or summary")
    spec = specs.validate(when)
    check_workflow_cadence(source, spec)
    first = specs.next_fire(spec, now, tz)
    if first is None:
        raise ValueError("that time has already passed")
    # a workflow routine (chunk 418, the weekly review) runs its named workflow, not a question
    is_workflow = bool((source or {}).get("workflow"))
    if kind == "schedule" and not (query_text or "").strip() and not is_workflow:
        raise ValueError("a schedule needs the question it runs")
    task = TeamsTask(id=uuid.uuid4(), customer_code=customer_code, owner_object_id=owner_object_id,
                     owner_name=owner_name, kind=kind, title=title.strip()[:200], note=(note or None),
                     site_id=site_id, company=company,
                     site_ids=sorted(set(site_ids)) if site_ids is not None else None,
                     when=spec, status="active", next_fire_at=first,
                     query_text=(query_text or "").strip() or None, skip_if=skip_if, target=target,
                     show_as=show_as, until=until, created_via=created_via, source=dict(source or {}),
                     target_group_id=_uuid_or_none(target_group_id), notify_bell=bool(notify_bell),
                     target_channel_id=_uuid_or_none(target_channel_id),
                     created_at=now, updated_at=now)
    db.add(task)
    await db.flush()
    return task


async def get(db: AsyncSession, customer_code: str, task_id: str) -> TeamsTask | None:
    try:
        key = uuid.UUID(str(task_id))
    except ValueError:
        return None
    return await db.scalar(select(TeamsTask).where(TeamsTask.customer_code == customer_code, TeamsTask.id == key))


async def list_for_owner(db: AsyncSession, customer_code: str, owner_object_id: str, *,
                         limit: int = 200) -> list[TeamsTask]:
    """One person's tasks, newest first, every status (the tab filters)."""
    return list((await db.execute(
        select(TeamsTask).where(TeamsTask.customer_code == customer_code,
                                TeamsTask.owner_object_id == owner_object_id)
        .order_by(TeamsTask.created_at.desc()).limit(limit))).scalars())


async def active_count(db: AsyncSession, customer_code: str, owner_object_id: str) -> int:
    """How many routines of one person are active: the ones that will fire, which the limit counts.

    (3 active, 1 paused, 2 stopped) -> 3
    """
    return int(await db.scalar(select(func.count()).select_from(TeamsTask).where(
        TeamsTask.customer_code == customer_code, TeamsTask.owner_object_id == owner_object_id,
        TeamsTask.status == "active")) or 0)


def pause_by_system(task: TeamsTask, reason: str, *, now: datetime) -> None:
    """Pause a routine that eSmart Eye stops itself, keeping why for its card.

    (active, "Paused after 3 failed runs in a row: …") -> paused, no next firing, the reason kept
    """
    task.status, task.next_fire_at, task.updated_at = "paused", None, now
    task.pause_reason = reason[:300]


async def claim_due(db: AsyncSession, *, now: datetime, limit: int = 50) -> list[TeamsTask]:
    """The active tasks whose time has come, locked for this transaction so a second consumer
    cannot fire them too (SKIP LOCKED); oldest due first."""
    return list((await db.execute(
        select(TeamsTask).where(TeamsTask.status == "active", TeamsTask.next_fire_at.is_not(None),
                                TeamsTask.next_fire_at <= now)
        .order_by(TeamsTask.next_fire_at).limit(limit).with_for_update(skip_locked=True))).scalars())



def advance(task: TeamsTask, *, fired_at: datetime, tz: ZoneInfo) -> None:
    """Book the next firing after one, or close the task when there is none (a once reminder is
    done, a once schedule or one past its end date is stopped).

    (reminder once) -> status done ; (schedule weekdays) -> next_fire_at next weekday
    """
    task.last_fired_at, task.fire_count, task.updated_at = fired_at, task.fire_count + 1, fired_at
    following = specs.next_fire(task.when, fired_at, tz)
    if task.until is not None and following is not None and following > task.until:
        following = None
    if following is None:
        task.status = "done" if task.kind == "reminder" else "stopped"
        task.done_at = fired_at
        task.next_fire_at = None
        return
    task.next_fire_at = following


def shape_of(task: TeamsTask) -> str:
    """What kind of routine a row is, from what it holds (step 15): a check runs a question, a
    report sends one to a channel, an action is something the person does.

    (query, target me) -> "check" ; (query, target channel) -> "report" ; (no query) -> "action"
    """
    if not (task.query_text or "").strip():
        return "action"
    return "report" if task.target == "channel" else "check"


#: how many weekdays a workflow routine fires on, by the period it covers (chunk 423): a review
#: covers its day or its week once, so a daily review fires every day and a weekly one on one day
_WEEKDAYS_OF_PERIOD = {"day": 7, "week": 1}


def check_workflow_cadence(source: Mapping[str, Any] | None, spec: Mapping[str, Any]) -> None:
    """Refuse a time that would break a workflow routine's period; other routines pass.

    >>> check_workflow_cadence({"workflow": "weekly_review", "period": "day"},
    ...                        {"kind": "recurring", "weekdays": [0, 1, 2, 3, 4, 5, 6]})
    >>> check_workflow_cadence({"query": "x"}, {"kind": "once"})
    """
    source = source or {}
    if not source.get("workflow"):
        return
    # Step 1: A workflow routine repeats, otherwise a time-only edit sent as "once only" quietly
    # ends a Daily review after one run
    period = source.get("period") or "week"
    days = _WEEKDAYS_OF_PERIOD.get(period)
    if spec.get("kind") != "recurring" or days is None:
        raise ValueError("a review repeats: " + ("every day" if period == "day" else "one day a week"))
    # Step 2: The weekdays match the period, otherwise a weekly review on two days reads the
    # same week twice and a daily review skips days
    if len(set(spec.get("weekdays") or [])) != days:
        raise ValueError("a daily review runs every day" if period == "day"
                         else "a weekly review runs on one day a week")


def apply(task: TeamsTask, action: str, fields: dict[str, Any], *, now: datetime, tz: ZoneInfo) -> str:
    """One change a person makes to their task row; the line that says what happened.

    (active schedule, "pause") -> "paused · <title>" ; ("repeat", {"when": weekdays 16:00}) -> rebooked ;
    ("edit", {"when": ...}) -> rebooked
    """
    if action not in ROW_ACTIONS:
        raise ValueError(f"unknown task action {action!r}")
    task.updated_at = now
    if action == "pause":
        task.status, task.next_fire_at = "paused", None
        return f"paused · {task.title}"
    if action == "resume":
        # a routine eSmart Eye paused starts clean: the reason goes and the count begins again
        task.status, task.pause_reason, task.failed_in_a_row = "active", None, 0
        task.next_fire_at = specs.next_fire(task.when, now, tz)
        if task.next_fire_at is None:
            raise ValueError("that time has already passed; edit the task first")
        return f"resumed · {task.title}"
    if action == "repeat":
        # Step 1: A one-off becomes a repeating routine: the same content on a recurring clock,
        # active again even when it was done, so "do this every shift" needs no retyping
        spec = specs.validate(fields.get("when") or {})
        check_workflow_cadence(task.source, spec)
        if spec.get("kind") != "recurring":
            raise ValueError("repeat needs a recurring time (weekdays and a time)")
        following = specs.next_fire(spec, now, tz)
        if following is None:
            raise ValueError("that time never comes")
        task.when, task.status, task.done_at, task.next_fire_at = spec, "active", None, following
        return f"repeats · {specs.when_text(spec, tz)} · {task.title}"
    if action in ("stop", "delete"):
        task.status, task.done_at, task.next_fire_at = "stopped", now, None
        return f"{'deleted' if action == 'delete' else 'stopped'} · {task.title}"
    # Step 1: An edit takes only the fields a person may change, and rebooks the firing when the
    # time changed, otherwise a schedule would keep its old clock
    for name in EDITABLE:
        if name in fields:
            value = fields[name]
            if name == "when":
                value = specs.validate(value or {})
                check_workflow_cadence(task.source, value)
            if name == "until":
                value = datetime.fromisoformat(str(value).replace("Z", "+00:00")) if value else None
            if name == "title" and not str(value or "").strip():
                raise ValueError("a task needs a title")
            if name in ("target_group_id", "target_channel_id"):
                value = _uuid_or_none(value)
            if name == "notify_bell":
                value = bool(value)
            setattr(task, name, value.strip()[:200] if name == "title" else value)
    if "when" in fields and task.status == "active":
        task.next_fire_at = specs.next_fire(task.when, now, tz)
    return f"changed · {task.title}"


async def copy_from(db: AsyncSession, task: TeamsTask, *, overrides: dict[str, Any], tz: ZoneInfo, now: datetime,
                    created_via: str, source: dict | None = None) -> TeamsTask:
    """A new task made from an old one (step 15: Plan again, Copy as new), the overrides on top;
    ValueError for a spec that is wrong.

    (done reminder, {"when": once tomorrow 05:30}) -> a new active reminder for tomorrow ;
    (a daily review) -> ValueError
    """
    # Step 1: Refuse a workflow routine, because a copy made of its plain fields loses the
    # workflow and would fail later as a schedule without a question
    if (task.source or {}).get("workflow"):
        raise ValueError(f"{task.title} cannot be copied; set up a new review instead")
    # Step 2: Start from the old routine's fields and put the person's changes on top
    fields: dict[str, Any] = {
        "kind": task.kind, "title": task.title, "when": dict(task.when), "note": task.note, "site_id": task.site_id,
        "query_text": task.query_text, "skip_if": task.skip_if, "target": task.target, "show_as": task.show_as,
        "until": None, "target_group_id": task.target_group_id, "notify_bell": bool(task.notify_bell),
    }
    for name, value in overrides.items():
        if name in EDITABLE:
            if name == "until":
                value = datetime.fromisoformat(str(value).replace("Z", "+00:00")) if value else None
            fields[name] = value
    # Step 3: Store the copy under the old routine's saved scope
    # the copy is the same person's routine about the same data, so it keeps the saved scope
    return await create(db, task.customer_code, owner_object_id=task.owner_object_id, owner_name=task.owner_name,
                        tz=tz, now=now, created_via=created_via, source={"task_id": str(task.id), **dict(source or {})},
                        company=task.company, site_ids=task.site_ids, **fields)


async def list_runs(db: AsyncSession, customer_code: str, owner_object_id: str, *, since: datetime,
                    limit: int = 200) -> list[tuple[TeamsTaskRun, TeamsTask]]:
    """One person's runs since a moment, newest first, each with its task (step 15, the History view)."""
    rows = await db.execute(
        select(TeamsTaskRun, TeamsTask).join(TeamsTask, TeamsTask.id == TeamsTaskRun.task_id)
        .where(TeamsTaskRun.customer_code == customer_code, TeamsTask.owner_object_id == owner_object_id,
               TeamsTaskRun.started_at >= since)
        .order_by(TeamsTaskRun.started_at.desc()).limit(limit))
    return [(run, task) for run, task in rows.all()]


async def purge_runs_before(db: AsyncSession, cutoff: datetime) -> int:
    """Drop the ledger rows older than the cutoff (step 15: 30 days); how many went."""
    result = await db.execute(delete(TeamsTaskRun).where(TeamsTaskRun.started_at < cutoff))
    return int(result.rowcount or 0)


def run_payload(run: TeamsTaskRun, task: TeamsTask, tz: ZoneInfo, *, with_blocks: bool,
                names: Mapping[str, str] | None = None, withheld_reason: str | None = None) -> dict:
    """One run as the History view draws it (step 15), with the scope it read and its label
    (chunk 297). `names` are the data space's sites, id to name.

    (a run of 915 for Brighton) -> {..., "company": "915", "site_ids": ["BRI"],
    "scope_label": "Company 915 · Brighton"}
    """
    # a result its owner may no longer open is listed with its scope and the reason, and
    # without a word or a figure of the answer (chunk 298)
    text = "" if withheld_reason else (run.text or "").strip()
    with_blocks = with_blocks and not withheld_reason
    return {
        "withheld_reason": withheld_reason,
        "company": run.company, "site_ids": list(run.site_ids) if run.site_ids is not None else None,
        "scope_label": scope_label.text(run.company, run.site_ids, names=names or {}),
        "id": str(run.id), "task_id": str(task.id), "title": task.title, "kind": task.kind, "shape": shape_of(task),
        "trigger": run.trigger, "by_name": run.by_name, "by_object_id": run.by_object_id,
        "outcome": run.outcome, "text": text[:500], "note": run.note, "error": run.error,
        "planned_at": _iso(run.planned_at), "started_at": _iso(run.started_at), "finished_at": _iso(run.finished_at),
        "has_blocks": bool(run.blocks) and not withheld_reason,
        **({"blocks": list(run.blocks or [])[:4]} if with_blocks else {}),
    }


async def recent_runs(db: AsyncSession, task_id: uuid.UUID, *, limit: int = 5) -> list[TeamsTaskRun]:
    return list((await db.execute(
        select(TeamsTaskRun).where(TeamsTaskRun.task_id == task_id)
        .order_by(TeamsTaskRun.planned_at.desc()).limit(limit))).scalars())


def _without_blocks(last_result: dict | None) -> dict | None:
    """The last result as the Routines row carries it: its words, not its blocks, which the page
    never reads there and which the History row keeps (step 41: a month grid is tens of KB).

    >>> _without_blocks({"text": "t", "blocks": [{"type": "heatmap"}]}), _without_blocks(None)
    ({'text': 't'}, None)
    """
    if not last_result:
        return last_result
    return {k: v for k, v in last_result.items() if k != "blocks"}


def task_payload(task: TeamsTask, tz: ZoneInfo, *, names: Mapping[str, str] | None = None) -> dict:
    """One task as the tab draws it, with the label of the scope it is saved for (chunk 297)."""
    last = task.last_result or {}
    return {
        "scope_label": scope_label.text(task.company, task.site_ids, names=names or {}),
        "id": str(task.id), "kind": task.kind, "shape": shape_of(task), "title": task.title, "note": task.note,
        "site_id": task.site_id, "company": task.company,
        "site_ids": list(task.site_ids) if task.site_ids is not None else None,
        "last_outcome": last.get("outcome"), "last_note": last.get("note"),
        "status": task.status, "when": dict(task.when), "when_text": specs.when_text(task.when, tz),
        "next_fire_at": _iso(task.next_fire_at), "last_fired_at": _iso(task.last_fired_at),
        "fire_count": task.fire_count, "query_text": task.query_text, "skip_if": task.skip_if,
        "target": task.target, "target_group_id": str(task.target_group_id) if task.target_group_id else None,
        "target_channel_id": str(task.target_channel_id) if task.target_channel_id else None,
        "show_as": task.show_as, "until": _iso(task.until),
        "created_via": task.created_via, "source": dict(task.source or {}), "last_result": _without_blocks(task.last_result),
        "proposed_by": task.proposed_by, "proposed_by_name": task.proposed_by_name,
        "pause_reason": task.pause_reason, "notify_bell": bool(task.notify_bell),
        "created_at": _iso(task.created_at), "updated_at": _iso(task.updated_at), "done_at": _iso(task.done_at),
        "can_undo_until": _iso(task.created_at + timedelta(minutes=10)) if task.status == "active" else None,
    }


def _uuid_or_none(value):
    if not value:
        return None
    try:
        return uuid.UUID(str(value))
    except ValueError:
        raise ValueError("that is not a group or channel id")


def _iso(value: datetime | None) -> str | None:
    return value.astimezone(timezone.utc).isoformat() if value else None
