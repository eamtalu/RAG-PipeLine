"""What people do with groups and channels (stage D, step 12), arriving as commands on the
question queue. Since program step 3:

- whoever may make groups (`manage_groups`) makes one, inside their own sites, connects a
  Teams channel for it, and changes or deletes the groups and channels they made;
- an Admin (the role) does so for every group and channel, whoever made it;
- a group posts only to channels its maker connected, so one person's group cannot be pointed
  at a channel whose readers they do not know;
- nobody changes a group that is about a site they may not see;
- anyone active joins or leaves a group, and a member, the maker or an Admin adds a colleague.

Every change is one audit line; the GROUPS rows are mirrored at once. Used by
app/services/teams/commands.py.
"""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config.database import async_session
from app.persistence.models.notification import CustomerNotificationChannel
from app.persistence.models.tenant_site import TenantSite
from app.services import access
from app.services.teams.command_outcome import CommandOutcome, Refused, receipt
from app.services.groups import channel_scope, routing, store
from app.services.groups import mirror as groups_mirror
from app.services.notifications import channel_secrets
from app.services.notifications.channels import get_channel
from app.services.notifications.events import NotificationEvent
from app.services.teams.contracts import QuestionJob
from app.services.teams.mirror import MirrorWriter, build_mirror_writer_from_settings

logger = logging.getLogger(__name__)

KINDS = ("group_set", "group_delete", "group_join", "group_leave", "group_member_add",
         "channel_set", "channel_delete", "channel_test")
#: Making a group and changing one's own; every group for an Admin.
GROUP_MANAGING = ("group_set", "group_delete")
#: Connecting a channel and changing one's own; every channel for an Admin.
CHANNEL_MANAGING = ("channel_set", "channel_delete", "channel_test")
MANAGING = GROUP_MANAGING + CHANNEL_MANAGING
MAKE_GROUPS = "manage_groups"
#: The role that manages every group and channel (the owner's decision, 28 Nov 2026).
ADMIN_ROLE = "admin"


async def run(job: QuestionJob, *, session_factory=None, mirror: MirrorWriter | None = None,
              now: datetime | None = None) -> CommandOutcome:
    """Run one group or channel command for the job's sender; the line the page shows.

    (ops manager: group_set Stock) -> "group Stock saved · 1 channel · 2 members" ;
    (picker: group_set) -> Refused ; (anyone: group_join) -> "joined Stock"
    """
    command = job.command
    if command is None or command.kind not in KINDS:
        raise ValueError("the job carries no group command")
    now = now or datetime.now(timezone.utc)
    actor = access.Actor(job.sender_object_id, job.sender_name)
    factory = session_factory or async_session
    async with factory() as db:
        # Step 1: The actor's own record decides: making or changing a group or a channel
        # needs the capability to make groups, or the Admin role; joining, leaving and adding
        # a colleague need an active record only (who may add whom is the handler's to check)
        record = await access.access_record_for(db, job.customer_code, job.sender_object_id)
        if record is None or not record.is_active:
            raise Refused("you have no active access record")
        manages_every_group = record.role_code == ADMIN_ROLE
        if command.kind in MANAGING and not manages_every_group \
                and not access.decide(record, MAKE_GROUPS).is_allowed:
            raise Refused(f"{record.role_name or record.role_code} may not make groups; "
                          "an Admin sets that under What each role can do")
        # a confirmed Ask form (step 18) was unwrapped into its own fields by the router
        payload = dict(command.payload)
        handler = _HANDLERS[command.kind]
        try:
            if command.kind in GROUP_MANAGING and payload.get("group_id"):
                # the site first: it is the stronger reason, and true for an Admin as well
                await _check_reach(db, record, str(payload["group_id"]))
                if not manages_every_group:
                    await _check_owner(db, record, str(payload["group_id"]))
            if command.kind in CHANNEL_MANAGING and payload.get("channel_id") and not manages_every_group:
                await _check_channel_owner(db, record, str(payload["channel_id"]))
            if command.kind == "group_set" and not manages_every_group:
                await _check_own_channels(db, record, payload)
            if command.kind == "group_member_add":
                payload["_manages_every_group"] = manages_every_group
            if command.kind == "group_set":
                # resolved here, because which sites a group may get depends on who asks
                payload["_sites"] = await _wanted_sites(db, record, payload)
            if command.kind == "channel_set":
                # chunk 306a: so are a channel's sites, for the same reason
                payload["_sites"] = await _wanted_channel_sites(db, record, payload)
            text, subject_kind, subject_id, detail = await handler(db, job, actor, payload, now)
        except ValueError as exc:
            raise Refused(str(exc))
        await access.record_audit_event(
            db, job.customer_code, actor_object_id=actor.object_id, actor_name=actor.name, action=f"{command.kind}",
            capability_code=_capability_used(command.kind, manages_every_group), decision="allowed",
            subject_kind=subject_kind, subject_id=subject_id, request_id=job.job_id,
            text=f"{actor.name or actor.object_id}: {text}", detail=detail, at=now)
        await db.commit()
        # Step 2: Mirror now, so the Admin tab sees the change on its next poll
        writer = mirror if mirror is not None else build_mirror_writer_from_settings()
        if writer is not None:
            try:
                people = [actor.object_id, *([str(payload["object_id"])] if command.kind == "group_member_add" else [])]
                await groups_mirror.mirror_customer(db, writer, job.customer_code, now=now, people=people)
            except Exception:
                logger.warning("group rows for %s not mirrored after %s", job.customer_code, command.kind, exc_info=True)
        return CommandOutcome(text, (receipt(text, reference=subject_id, now=now),))


def _capability_used(kind: str, manages_every_group: bool) -> str | None:
    """The capability an audit line names for a command; none for what the Admin role does
    as an Admin, and none for joining.

    >>> _capability_used("channel_set", False), _capability_used("group_set", False)
    ('manage_groups', 'manage_groups')
    >>> _capability_used("group_set", True) is None, _capability_used("group_join", False) is None
    (True, True)
    """
    return MAKE_GROUPS if kind in MANAGING and not manages_every_group else None


async def _check_owner(db: AsyncSession, record: access.AccessRecord, group_id: str) -> None:
    """Refuse a change to a group someone else made, for a person who manages only their own.

    (Sam, the group Sam made) -> fine ; (Sue, the group Sam made) -> ValueError naming Sam
    """
    group = await store.get_group(db, record.customer_code, group_id)
    if group is None or group.created_by == record.object_id:
        return  # a group that is gone is reported by the handler
    maker = await access.get_user(db, record.customer_code, group.created_by) if group.created_by else None
    name = (maker.display_name if maker is not None else None) or "someone else"
    raise ValueError(f"this group was made by {name}; they or an Admin change it")


async def _check_channel_owner(db: AsyncSession, record: access.AccessRecord, channel_id: str) -> None:
    """Refuse a change, a test or a delete of a channel someone else connected.

    (Sam, the channel Sam connected) -> fine ; (Sam, one connected by Ada, or before channels
    had an owner) -> ValueError
    """
    try:
        key = uuid.UUID(channel_id)
    except ValueError:
        return  # the handler names a bad id
    row = await db.get(CustomerNotificationChannel, key)
    if row is None or row.customer_code != record.customer_code or row.created_by == record.object_id:
        return  # a channel that is gone is reported by the handler
    raise ValueError("this channel was connected by someone else; they or an Admin change it")


async def _check_own_channels(db: AsyncSession, record: access.AccessRecord, payload: dict) -> None:
    """Refuse a group that posts to a channel its maker did not connect, unless the group
    already posts there.

    (Sam ticks the channel Sam connected) -> fine ; (Sam ticks "london-ops", connected by Ada)
    -> ValueError naming it

    A group's sites limit what is posted; who reads a channel is known only to whoever
    connected it. So a maker posts only where they connected, and an Admin anywhere.
    """
    wanted = {str(c) for c in (payload.get("channel_ids") or [])}
    if not wanted:
        return
    kept: set[str] = set()
    if payload.get("group_id"):
        kept = {str(c) for v in await store.list_groups(db, record.customer_code)
                if str(v.group.id) == str(payload["group_id"]) for c in v.channel_ids}
    for channel in await store.customer_channels(db, record.customer_code):
        if str(channel.id) in wanted - kept and channel.created_by != record.object_id:
            raise ValueError(f"{channel.name} was connected by someone else; "
                             "pick a channel you connected, or connect one")


async def _check_reach(db: AsyncSession, record: access.AccessRecord, group_id: str) -> None:
    """Refuse a change to a group that is about a site the person may not see.

    (Bea of BRI, "LON · Stock") -> ValueError naming LON ; (Bea, "All sites · Ops") -> ValueError ;
    (Bea, "BRI · Stock") -> fine ; (Olu of all sites, any group) -> fine

    Changing a group can point it at another channel, so whoever changes it must be allowed
    everything it carries; otherwise a London group's alerts could be sent to a channel a
    Brighton person linked.
    """
    current = await store.sites_of(db, record.customer_code, group_id, include_disabled=True)
    if current is None or record.all_sites:
        return  # a group that is gone is reported by the handler
    if current.all_sites:
        raise ValueError("this group is about every site; someone who may see every site changes it")
    beyond = [site for site in current.site_ids if not record.may_see(site)]
    if beyond:
        raise ValueError(f"this group is about {', '.join(beyond)}, which you may not see; "
                         "someone who may see it changes it")


async def _wanted_channel_sites(db: AsyncSession, record: access.AccessRecord,
                                payload: dict) -> channel_scope.ChannelSites | None:
    """The sites a channel_set asks for, checked against what the channel already covers."""
    current = None
    if payload.get("channel_id"):
        try:
            row = await db.get(CustomerNotificationChannel, uuid.UUID(str(payload["channel_id"])))
        except ValueError:
            row = None
        if row is not None and row.customer_code == record.customer_code:
            current = await channel_scope.sites_of(db, row)
    return await channel_scope.wanted_sites(db, record, payload, current)


async def _wanted_sites(db: AsyncSession, record: access.AccessRecord, payload: dict) -> store.GroupSites | None:
    """The sites a group_set asks for, refused when they reach past the person asking; None to
    leave an existing group's sites as they are.

    (Bea of BRI, new group, nothing named) -> BRI ; (Bea, site_ids [BRI, LON]) -> ValueError ;
    (Bea, an all-sites group, nothing named) -> None ; (Olu of all sites, all_sites) -> all
    """
    group_id, all_sites, site_ids = payload.get("group_id"), payload.get("all_sites"), payload.get("site_ids")
    # Step 1: Nothing named keeps what the group has; a new group starts with its maker's own
    # reach, never wider, so a form that does not know about sites cannot open one up
    if all_sites is None and site_ids is None:
        if group_id:
            return None
        return store.GroupSites.of(record.all_sites, record.site_ids)
    wanted = store.GroupSites.of(bool(all_sites), [str(s).strip() for s in (site_ids or []) if str(s).strip()])
    current = await store.sites_of(db, record.customer_code, group_id) if group_id else None
    # Step 2: What the group already has may stay, because keeping it widens nothing; only
    # what is added must be inside the asker's own sites
    if wanted.all_sites:
        if not record.all_sites and not (current is not None and current.all_sites):
            raise ValueError("a group about every site is made by someone who may see every site")
        return wanted
    if not wanted.site_ids:
        raise ValueError("a group needs at least one site, or every site")
    known = {site.site_id: site.active for site in (await db.execute(select(TenantSite).where(
        TenantSite.customer_code == record.customer_code))).scalars()}
    kept = set(current.site_ids) if current is not None and not current.all_sites else set()
    for site in wanted.site_ids:
        if site in kept:
            continue
        if site not in known:
            raise ValueError(f"{site} is not a site of this customer")
        if not known[site]:
            raise ValueError(f"{site} is retired; a group is about sites in use")
        if not record.may_see(site):
            raise ValueError(f"{site} is not one of your sites")
    return wanted


async def _group_set(db: AsyncSession, job: QuestionJob, actor: access.Actor, payload: dict, now: datetime):
    group = await store.set_group(
        db, job.customer_code, group_id=payload.get("group_id"), name=str(payload.get("name") or ""),
        topics=payload.get("topics"), min_severity=payload.get("min_severity"), channel_ids=payload.get("channel_ids"),
        member_object_ids=payload.get("members"), actor_object_id=actor.object_id, now=now,
        max_per_hour=payload.get("max_per_hour"), sites=payload.get("_sites"))
    sites = await store.sites_of(db, job.customer_code, group.id) or store.GroupSites()
    shown = routing.display_name(group.name, sites.all_sites, sites.site_ids)
    channels, members = len(payload.get("channel_ids") or []), len(payload.get("members") or [])
    text = (f"group {shown} saved · {channels} channel{'s' if channels != 1 else ''} · "
            f"{members} member{'s' if members != 1 else ''} · {group.max_per_hour} card{'s' if group.max_per_hour != 1 else ''} an hour")
    return text, "group", str(group.id), {"topics": group.topics, "min_severity": group.min_severity,
                                           "max_per_hour": group.max_per_hour,
                                           "all_sites": sites.all_sites, "site_ids": list(sites.site_ids)}


async def _group_delete(db: AsyncSession, job: QuestionJob, actor: access.Actor, payload: dict, now: datetime):
    group = await store.delete_group(db, job.customer_code, str(payload.get("group_id") or ""))
    return f"group {group.name} deleted", "group", str(group.id), None


async def _group_join(db: AsyncSession, job: QuestionJob, actor: access.Actor, payload: dict, now: datetime):
    group = await store.set_membership(db, job.customer_code, str(payload.get("group_id") or ""), actor.object_id,
                                       join=True, actor_object_id=actor.object_id, now=now)
    return f"joined {group.name}", "group", str(group.id), None


async def _group_leave(db: AsyncSession, job: QuestionJob, actor: access.Actor, payload: dict, now: datetime):
    group = await store.set_membership(db, job.customer_code, str(payload.get("group_id") or ""), actor.object_id,
                                       join=False, actor_object_id=actor.object_id, now=now)
    return f"left {group.name}", "group", str(group.id), None


async def _group_member_add(db: AsyncSession, job: QuestionJob, actor: access.Actor, payload: dict, now: datetime):
    """A member, the group's maker or someone who manages every group adds a colleague to it.
    A member sees the group's name in the app; what anyone is sent follows their own sites.

    (Pat, a member, adds Sue) -> "Sue Super added to BRI · Night shift" ; (a stranger adds) -> ValueError
    """
    group = await store.get_group(db, job.customer_code, str(payload.get("group_id") or ""))
    if group is None:
        raise ValueError("that group no longer exists")
    is_member = any(g.id == group.id for g in await store.groups_of(db, job.customer_code, actor.object_id))
    if not (is_member or group.created_by == actor.object_id or payload.get("_manages_every_group")):
        raise ValueError("a colleague is added by a member of the group, by who made it or by an Admin")
    colleague = await access.get_user(db, job.customer_code, str(payload.get("object_id") or ""))
    if colleague is None or colleague.status != "active":
        raise ValueError("there is no such person with access for this customer")
    await store.set_membership(db, job.customer_code, str(group.id), colleague.object_id, join=True,
                               actor_object_id=actor.object_id, now=now)
    sites = await store.sites_of(db, job.customer_code, group.id, include_disabled=True) or store.GroupSites()
    shown = routing.display_name(group.name, sites.all_sites, sites.site_ids)
    return (f"{colleague.display_name or colleague.object_id} added to {shown}", "group", str(group.id),
            {"added": colleague.object_id})


async def _channel_set(db: AsyncSession, job: QuestionJob, actor: access.Actor, payload: dict, now: datetime):
    """Add a Teams channel by its webhook, or rename one / replace its webhook; the webhook goes
    into the secret store, never into the row."""
    name = str(payload.get("name") or "").strip()[:128]
    if not name:
        raise ValueError("a channel needs a name")
    channel_type = str(payload.get("channel_type") or "teams").strip().lower()
    if get_channel(channel_type) is None:
        raise ValueError(f"no adapter for channel type {channel_type!r}")
    webhook = str(payload.get("webhook_url") or "").strip()
    existing = None
    if payload.get("channel_id"):
        try:
            key = uuid.UUID(str(payload["channel_id"]))
        except ValueError:
            raise ValueError("channel_id is not a channel id")
        existing = await db.get(CustomerNotificationChannel, key)
        if existing is None or existing.customer_code != job.customer_code:
            raise ValueError("that channel no longer exists")
    if existing is None and not webhook.startswith("https://"):
        raise ValueError("a new channel needs its webhook URL (https://…)")
    # Step 1: A channel the web app uses keeps running: Teams may manage who posts there, but not
    # turn it off, otherwise a trigger manager could silence the web app's error alerts
    is_enabled = bool(payload.get("enabled", existing.enabled if existing is not None else True))
    if existing is not None and existing.gets_web_alerts and not is_enabled:
        raise ValueError(f"{existing.name} also gets web app alerts; it is managed in the web app "
                         "and cannot be turned off from Teams")
    company = (await channel_scope.check_company(db, job.customer_code, payload["company"])
               if "company" in payload else (existing.company if existing is not None else None))
    posters = await channel_scope.wanted_posters(db, job.customer_code, payload.get("posters"))
    sites = payload.get("_sites")
    channel_id = existing.id if existing is not None else uuid.uuid4()
    config = await channel_secrets.seal_config(
        db, customer_code=job.customer_code, channel_id=channel_id,
        config={"webhook_url": webhook} if webhook else {"webhook_url_set": True},
        previous=existing.config if existing is not None else None)
    # Step 2: Write the row; a channel connected from Teams starts without web app alerts, so it
    # never begins receiving every error the moment it is connected
    if existing is None:
        db.add(CustomerNotificationChannel(
            id=channel_id, customer_code=job.customer_code, channel_type=channel_type, name=name, config=config,
            enabled=True, created_by=actor.object_id, company=company,
            all_sites=bool(sites.all_sites) if sites is not None else False,
            gets_web_alerts=bool(payload.get("gets_web_alerts", False))))
    else:
        existing.name, existing.config, existing.enabled, existing.company = name, config, is_enabled, company
        if sites is not None:
            existing.all_sites = sites.all_sites
        if "gets_web_alerts" in payload:
            existing.gets_web_alerts = bool(payload["gets_web_alerts"])
    await db.flush()
    # Step 3: Its sites and posters, replaced only where the command named them
    await channel_scope.store_scope(db, channel_id, sites=sites, posters=posters)
    await db.flush()
    return f"channel {name} saved", "channel", str(channel_id), {"channel_type": channel_type, "company": company}


async def _channel_delete(db: AsyncSession, job: QuestionJob, actor: access.Actor, payload: dict, now: datetime):
    try:
        key = uuid.UUID(str(payload.get("channel_id") or ""))
    except ValueError:
        raise ValueError("channel_id is not a channel id")
    row = await db.get(CustomerNotificationChannel, key)
    if row is None or row.customer_code != job.customer_code:
        raise ValueError("that channel no longer exists")
    # chunk 306a: a connection still in use stays; the actual Teams channel is never touched
    used = await channel_scope.dependencies(db, row)
    if channel_scope.WEB_APP_USE in used:
        raise ValueError(f"{row.name} also gets web app alerts; it is managed in the web app "
                         "and cannot be removed from Teams")
    if used:
        raise ValueError(f"{row.name} is still used by {', '.join(used)}; change those first")
    await channel_secrets.delete_for_channel(db, row)
    await db.delete(row)
    await db.flush()
    return f"channel {row.name} deleted", "channel", str(key), None


async def _channel_test(db: AsyncSession, job: QuestionJob, actor: access.Actor, payload: dict, now: datetime):
    """Send one test card straight to the channel, as the ops API's test does."""
    try:
        key = uuid.UUID(str(payload.get("channel_id") or ""))
    except ValueError:
        raise ValueError("channel_id is not a channel id")
    row = await db.get(CustomerNotificationChannel, key)
    if row is None or row.customer_code != job.customer_code:
        raise ValueError("that channel no longer exists")
    adapter = get_channel(row.channel_type)
    if adapter is None:
        raise ValueError(f"no adapter for channel type {row.channel_type!r}")
    event = NotificationEvent(event_type="test", customer_code=job.customer_code, severity="info",
                              title=f"eSmart Eye test from {actor.name or actor.object_id}",
                              summary="If you can read this, the channel is wired.", dedup_key=f"test:{key}:{uuid.uuid4()}")
    try:
        await adapter.send(event, await channel_secrets.reveal_config(db, row))
    except Exception as exc:  # noqa: BLE001 - the person reads the reason
        raise ValueError(f"the test card did not land: {exc}")
    return f"test card sent to {row.name}", "channel", str(key), None


_HANDLERS = {
    "group_set": _group_set,
    "group_delete": _group_delete,
    "group_join": _group_join,
    "group_leave": _group_leave,
    "group_member_add": _group_member_add,
    "channel_set": _channel_set,
    "channel_delete": _channel_delete,
    "channel_test": _channel_test,
}
