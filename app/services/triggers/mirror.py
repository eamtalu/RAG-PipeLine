"""One person's check triggers for the Triggers page, as the user_triggers row (chunk 306c).

It carries the person's triggers with what each did today, the four checks a trigger may watch, and
only the channels the person may post to now, each with its scope and nothing about what else posts
there. Written after every trigger command and by the minute sweep. Used by commands.py and the consumer.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.persistence.models.notification import CustomerNotificationChannel
from app.persistence.models.teams_trigger import TeamsTrigger, TeamsTriggerFiring
from app.persistence.repositories.customer_repository import get_customer_timezone
from app.services import access, scoped_data
from app.services.teams import scope_label
from app.services.teams.mirror import ChangeTracker, MirrorWriter, envelope, write_if_changed
from app.services.triggers import eligibility, store

logger = logging.getLogger(__name__)


async def person_payload(db: AsyncSession, customer_code: str, object_id: str, *, now: datetime) -> dict:
    """The user_triggers row of one person.

    (Amin with one trigger that fired twice today) -> {"triggers": [{..., "fired_today": 2}], "channels": [...]}
    """
    company = await scoped_data.company_for(db, customer_code)
    names = await scope_label.site_names(db, customer_code)
    tz = ZoneInfo(await get_customer_timezone(db, customer_code))
    midnight = now.astimezone(tz).replace(hour=0, minute=0, second=0, microsecond=0)
    rows = (await db.execute(select(TeamsTrigger).where(
        TeamsTrigger.customer_code == customer_code, TeamsTrigger.owner_object_id == object_id)
        .order_by(TeamsTrigger.created_at))).scalars().all()
    channels = {c.id: c for c in (await db.execute(select(CustomerNotificationChannel).where(
        CustomerNotificationChannel.customer_code == customer_code))).scalars()}
    eligible = await eligibility.eligible_channels(db, customer_code, object_id, company=company)
    labels = {e.id: e.scope_label for e in eligible}
    triggers = []
    for t in rows:
        # Step 1: What it did today and when it last fired, from its firing rows
        fired_today, last = (await db.execute(select(
            func.count().filter(TeamsTriggerFiring.fired_at >= midnight), func.max(TeamsTriggerFiring.fired_at))
            .where(TeamsTriggerFiring.trigger_id == t.id))).one()
        channel = channels.get(t.channel_id) if t.channel_id else None
        check = store.check_of(t.check_id)
        triggers.append({
            "id": str(t.id), "check_id": t.check_id, "check_name": check.name if check else t.check_id,
            "min_severity": t.min_severity, "days": t.days, "all_sites": t.all_sites,
            "site_ids": list(t.site_ids or []),
            "scope_label": scope_label.text(t.company, None if t.all_sites else list(t.site_ids or []), names=names),
            "notify_me": t.notify_me,
            "channel": {"id": str(channel.id), "name": channel.name, "scope_label": labels.get(str(channel.id))}
            if channel is not None else None,
            "enabled": t.enabled, "fired_today": int(fired_today or 0),
            "last_fired_at": last.isoformat() if last else None})
    return {
        "as_of": now.isoformat(),
        "can_post": await eligibility.person_problem(db, customer_code, object_id) is None,
        "checks": [{"id": c.id, "name": c.name, "area": c.area} for c in store.ISSUE_CHECKS.values()],
        "channels": [{"id": e.id, "name": e.name, "scope_label": e.scope_label} for e in eligible],
        "triggers": triggers,
    }


async def mirror_person(db: AsyncSession, writer: MirrorWriter, customer_code: str, object_id: str, *,
                        now: datetime | None = None, tracker: ChangeTracker | None = None) -> bool:
    """Write one person's user_triggers row; whether it was written."""
    now = now or datetime.now(timezone.utc)
    payload = await person_payload(db, customer_code, object_id, now=now)
    return await write_if_changed(writer, tracker, envelope(
        "user_triggers", customer_code, payload=payload, as_of=now.isoformat(), now=now.timestamp(),
        user_id=object_id), now=now.timestamp())


async def sweep_once(mirror: MirrorWriter, *, only: list[str] | None = None, tracker: ChangeTracker | None = None,
                     session_factory=None, now: datetime | None = None) -> int:
    """Rewrite the row of every active person of every bound customer (or `only`); rows written."""
    from app.config.database import async_session
    from app.persistence.repositories.teams_repository import TeamsBindingRepository

    factory = session_factory or async_session
    written = 0
    async with factory() as db:
        codes = list(only) if only is not None else sorted(
            {b.customer_code for b in await TeamsBindingRepository(db).list_all() if b.enabled})
        for code in codes:
            try:
                for person in await access.list_users(db, code):
                    if person.object_id and person.status == "active":
                        written += await mirror_person(db, mirror, code, person.object_id, now=now, tracker=tracker)
            except Exception:
                logger.exception("triggers.sweep_failed customer=%s", code)
    return written
