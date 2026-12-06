"""What a person does with their check triggers, arriving as commands (chunk 306c, Phase 4 Triggers).

trigger_set makes or changes one, trigger_switch turns one on or off, trigger_delete removes one. A
trigger belongs to whoever made it; nobody changes another person's. Turning a trigger off or removing
it never touches its channel. Each change is one audit line and the person's user_triggers row is
rewritten at once. Refused in Test by app/services/teams/commands.py (the `trigger_` prefix).
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone

from app.config.database import async_session
from app.persistence.models.teams_trigger import TeamsTrigger
from app.services import access
from app.services.teams.command_outcome import CommandOutcome, Refused, receipt
from app.services.teams.contracts import QuestionJob
from app.services.teams.mirror import MirrorWriter, build_mirror_writer_from_settings
from app.services.triggers import mirror as triggers_mirror
from app.services.triggers import store

logger = logging.getLogger(__name__)

KINDS = ("trigger_set", "trigger_switch", "trigger_delete")


async def _set(db, job: QuestionJob, record: access.AccessRecord, payload: dict, now: datetime) -> tuple[str, str]:
    """Make or change the sender's trigger; the line and the trigger id."""
    current = (await store.own_trigger(db, job.customer_code, record.object_id, payload["trigger_id"])
               if payload.get("trigger_id") else None)
    wanted, company = await store.wanted(db, record, payload, current=current)
    row = current or TeamsTrigger(customer_code=job.customer_code, owner_object_id=record.object_id,
                                  created_by=record.object_id, created_at=now)
    row.company, row.check_id, row.min_severity, row.days = company, wanted.check_id, wanted.min_severity, wanted.days
    row.all_sites, row.site_ids = wanted.all_sites, list(wanted.site_ids)
    row.notify_me, row.channel_id, row.enabled, row.updated_at = wanted.notify_me, wanted.channel_id, wanted.enabled, now
    if current is None:
        db.add(row)
    await db.flush()
    return f"Trigger saved: {store.sentence(row)}", str(row.id)


async def _switch(db, job: QuestionJob, record: access.AccessRecord, payload: dict, now: datetime) -> tuple[str, str]:
    """Turn the sender's trigger on or off; its channel stays connected either way."""
    row = await store.own_trigger(db, job.customer_code, record.object_id, payload.get("trigger_id"))
    row.enabled, row.updated_at = bool(payload.get("enabled")), now
    return f"Trigger turned {'on' if row.enabled else 'off'}", str(row.id)


async def _delete(db, job: QuestionJob, record: access.AccessRecord, payload: dict, now: datetime) -> tuple[str, str]:
    """Remove the sender's trigger; the channel and its other uses are untouched."""
    row = await store.own_trigger(db, job.customer_code, record.object_id, payload.get("trigger_id"))
    trigger_id = str(row.id)
    await db.delete(row)
    return "Trigger removed", trigger_id


_HANDLERS = {"trigger_set": _set, "trigger_switch": _switch, "trigger_delete": _delete}


async def run(job: QuestionJob, *, session_factory=None, mirror: MirrorWriter | None = None,
              now: datetime | None = None) -> CommandOutcome:
    """Run one trigger command for the job's sender; the line the page shows.

    (trigger_set counts_match high, Notify me) -> "Trigger saved: When Counts match the system finds a
    High issue" ; (another person's trigger, a check without issues, a channel not open to them) -> Refused
    """
    command = job.command
    if command is None or command.kind not in KINDS:
        raise ValueError("the job carries no trigger command")
    now = now or datetime.now(timezone.utc)
    factory = session_factory or async_session
    async with factory() as db:
        # Step 1: Only an active person acts, and only on their own triggers
        record = await access.access_record_for(db, job.customer_code, job.sender_object_id)
        if record is None or not record.is_active:
            raise Refused("you have no active access record")
        try:
            text, trigger_id = await _HANDLERS[command.kind](db, job, record, dict(command.payload), now)
        except ValueError as exc:
            raise Refused(str(exc))
        await access.record_audit_event(
            db, job.customer_code, actor_object_id=record.object_id, actor_name=record.display_name,
            action=command.kind, capability_code=None, decision="allowed", subject_kind="trigger",
            subject_id=trigger_id, request_id=job.job_id, text=f"{record.display_name}: {text}", at=now)
        await db.commit()
        # Step 2: Mirror the person's row now, so the Triggers page shows the change on its next poll
        writer = mirror if mirror is not None else build_mirror_writer_from_settings()
        if writer is not None:
            try:
                await triggers_mirror.mirror_person(db, writer, job.customer_code, record.object_id, now=now)
            except Exception:
                logger.warning("triggers.mirror_failed customer=%s", job.customer_code, exc_info=True)
    return CommandOutcome(text, (receipt(text, reference=trigger_id, now=now),))
