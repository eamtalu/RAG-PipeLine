"""The rows the edge reads for groups (stage D, step 12): `GROUPS` per customer (the groups with
their channels and members, the channels without their secrets) and `USER#<id>#GROUPS` per
person (the groups they belong to, by name). Rewritten after every command and by the consumer's
access sweep every minute (unchanged rows are skipped).
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone

from sqlalchemy.ext.asyncio import AsyncSession

from app.services.teams import scope_label
from app.services import access
from app.services.groups import caps, routing, store
from app.services.groups import channel_scope
from app.services.notifications import channel_secrets
from app.services.teams.mirror import ChangeTracker, MirrorWriter, envelope, write_if_changed

logger = logging.getLogger(__name__)


async def groups_payload(db: AsyncSession, customer_code: str, *, now: datetime | None = None) -> dict:
    """The customer's groups and channels as the Admin tab draws them; no secrets."""
    now = now or datetime.now(timezone.utc)
    channels = await store.customer_channels(db, customer_code)
    # who made each group and connected each channel, by name, so an Admin sees them per
    # person, and the active people a member can add as a colleague (program step 3)
    people = [u for u in await access.list_users(db, customer_code) if u.object_id]
    names_of = {u.object_id: u.display_name for u in people}
    names = {c.id: c.name for c in channels}
    views = await store.list_groups(db, customer_code)
    site_names = await scope_label.site_names(db, customer_code)
    window = routing.window_start(now)
    counts = await caps.window_counts(db, customer_code, window)
    return {
        "as_of": now.isoformat(),
        "topics": ["advisory:delivery", "advisory:stock", "advisory:location", "schedule"],
        "window_start": window.isoformat(),
        "channels": [await _channel_payload(db, c, names_of, site_names) for c in channels],
        "people": [{"object_id": u.object_id, "name": u.display_name or u.object_id}
                   for u in people if u.status == "active"],
        # chunk 300: the company a group is approved for, and the label of its scope, to show
        # on the Admin screen. Display only: what may be posted is decided where it is posted
        "groups": [{**store.group_payload(v, names, counts.get(v.group.id)),
                    "created_by_name": names_of.get(v.group.created_by),
                    "company": v.group.company,
                    "scope_label": scope_label.text(
                        v.group.company, None if v.sites.all_sites else list(v.sites.site_ids), names=site_names)}
                   for v in views],
    }


async def _channel_payload(db: AsyncSession, channel, names_of: dict, site_names: dict) -> dict:
    """One channel as the Admin tab draws it: its scope, posters, web app alerts and what uses it.

    `used_by` is for whoever manages channels, shown when they turn one off or remove it (chunk 306a).
    """
    sites = await channel_scope.sites_of(db, channel)
    return {"id": str(channel.id), "name": channel.name, "channel_type": channel.channel_type,
            "enabled": channel.enabled, "config": channel_secrets.public_config(channel.config),
            "created_by": channel.created_by, "created_by_name": names_of.get(channel.created_by),
            "company": channel.company, "all_sites": sites.all_sites, "site_ids": list(sites.site_ids),
            "scope_label": scope_label.text(channel.company, None if sites.all_sites else list(sites.site_ids),
                                            names=site_names) if (sites.all_sites or sites.site_ids) else None,
            "posters": [{"kind": k, "value": v, "name": names_of.get(v, v) if k == "person" else v}
                        for k, v in await channel_scope.posters_of(db, channel.id)],
            "gets_web_alerts": channel.gets_web_alerts,
            "used_by": await channel_scope.dependencies(db, channel)}


async def mirror_customer(db: AsyncSession, mirror: MirrorWriter, customer_code: str, *,
                          tracker: ChangeTracker | None = None, now: datetime | None = None,
                          people: list[str] | None = None) -> int:
    """Rewrite the customer's GROUPS row and the USER#<id>#GROUPS row of every member (or of
    `people`); rows written."""
    now = now or datetime.now(timezone.utc)
    payload = await groups_payload(db, customer_code, now=now)
    env = envelope("groups", customer_code, payload=payload, as_of=payload["as_of"], now=now.timestamp())
    written = int(await write_if_changed(mirror, tracker, env, now=now.timestamp()))
    members = set(people or [])
    for g in payload["groups"]:
        members.update(g["members"])
    for object_id in sorted(members):
        mine = [{"id": g["id"], "name": g["name"], "display_name": g["display_name"], "topics": g["topics"]}
                for g in payload["groups"] if object_id in g["members"]]
        env = envelope("user_groups", customer_code, payload={"object_id": object_id, "as_of": payload["as_of"], "groups": mine},
                       as_of=payload["as_of"], now=now.timestamp(), user_id=object_id)
        written += int(await write_if_changed(mirror, tracker, env, now=now.timestamp()))
    return written


async def sweep_once(mirror: MirrorWriter, *, only: list[str] | None = None, tracker: ChangeTracker | None = None,
                     session_factory=None, now: datetime | None = None) -> dict[str, int]:
    """Rewrite the group rows of every bound customer (or `only`); rows written per customer."""
    from app.config.database import async_session
    from app.persistence.repositories.teams_repository import TeamsBindingRepository

    factory = session_factory or async_session
    written: dict[str, int] = {}
    async with factory() as db:
        codes = list(only) if only is not None else sorted(
            {b.customer_code for b in await TeamsBindingRepository(db).list_all() if b.enabled})
        for code in codes:
            try:
                written[code] = await mirror_customer(db, mirror, code, tracker=tracker, now=now)
            except Exception:
                logger.exception("group rows for %s not mirrored", code)
    return written
