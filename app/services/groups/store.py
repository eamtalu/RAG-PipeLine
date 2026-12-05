"""The notification groups tables (stage D, step 12): making, changing and removing groups, their
channels and their members, and the one lookup the dispatchers make: which channels and which
people take a finding of a topic and severity. Since program step 3 a group is about some sites
(`GroupSites`), and a finding reaches it only when its place is one of them. Used by commands.py,
mirror.py and the advisories and tasks runners.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.persistence.models.advisory import Advisory
from app.persistence.models.notification import CustomerNotificationChannel
from app.persistence.models.notification_group import (
    NotificationGroup,
    NotificationGroupChannel,
    NotificationGroupMember,
    NotificationGroupSite,
)
from app.services import scoped_data
from app.services.groups import routing


@dataclass(frozen=True)
class GroupSites:
    """The sites a group is about: every site of the customer, or the ones listed."""

    all_sites: bool = True
    site_ids: tuple[str, ...] = ()

    @classmethod
    def of(cls, all_sites: bool, site_ids) -> "GroupSites":
        """The same choice in one shape: no list for every site, a sorted one otherwise.

        >>> GroupSites.of(True, ["BRI"]), GroupSites.of(False, ["LON", "BRI", "BRI"])
        (GroupSites(all_sites=True, site_ids=()), GroupSites(all_sites=False, site_ids=('BRI', 'LON')))
        """
        return cls(True, ()) if all_sites else cls(False, tuple(sorted(set(site_ids))))


@dataclass(frozen=True)
class Route:
    """Where a finding goes: the groups that took it, their channels, and their members."""

    group_ids: tuple[str, ...] = ()
    group_names: tuple[str, ...] = ()
    channel_ids: tuple[str, ...] = ()
    member_object_ids: tuple[str, ...] = ()

    @property
    def is_empty(self) -> bool:
        return not self.group_ids


@dataclass
class GroupView:
    """A group with what hangs off it, as the store returns it."""

    group: NotificationGroup
    channel_ids: list[uuid.UUID] = field(default_factory=list)
    member_object_ids: list[str] = field(default_factory=list)
    #: The listed sites; not read while the group is about every site.
    site_ids: list[str] = field(default_factory=list)

    @property
    def sites(self) -> GroupSites:
        return GroupSites.of(self.group.all_sites is not False, self.site_ids)

    @property
    def display_name(self) -> str:
        """The name as it is shown and posted, its sites in front: "BRI · Stock alerts"."""
        return routing.display_name(self.group.name, self.sites.all_sites, self.sites.site_ids)


def route_of(views: list[GroupView] | tuple[GroupView, ...]) -> Route:
    """The one route for a set of groups: their ids and names in order, their channels and members
    without repeats.

    ([BRI Stock on ch1 with u-1, all-sites Ops on ch1 and ch2]) ->
    Route((s, o), ("BRI · Stock", "All sites · Ops"), (ch1, ch2), (u-1,)) ; ([]) -> empty
    """
    channels: list[str] = []
    members: list[str] = []
    for v in views:
        channels.extend(str(c) for c in v.channel_ids if str(c) not in channels)
        members.extend(m for m in v.member_object_ids if m not in members)
    return Route(group_ids=tuple(str(v.group.id) for v in views), group_names=tuple(v.display_name for v in views),
                 channel_ids=tuple(channels), member_object_ids=tuple(members))


async def list_groups(db: AsyncSession, customer_code: str, *, include_disabled: bool = True) -> list[GroupView]:
    """Every group of a customer with its channels and members, by name."""
    q = select(NotificationGroup).where(NotificationGroup.customer_code == customer_code)
    if not include_disabled:
        q = q.where(NotificationGroup.enabled.is_(True))
    groups = list((await db.execute(q.order_by(NotificationGroup.name))).scalars())
    if not groups:
        return []
    ids = [g.id for g in groups]
    channels = (await db.execute(select(NotificationGroupChannel).where(NotificationGroupChannel.group_id.in_(ids)))).scalars()
    members = (await db.execute(select(NotificationGroupMember).where(NotificationGroupMember.group_id.in_(ids)))).scalars()
    sites = (await db.execute(select(NotificationGroupSite).where(
        NotificationGroupSite.group_id.in_(ids)).order_by(NotificationGroupSite.site_id))).scalars()
    views = {g.id: GroupView(group=g) for g in groups}
    for s in sites:
        views[s.group_id].site_ids.append(s.site_id)
    for c in channels:
        views[c.group_id].channel_ids.append(c.channel_id)
    for m in members:
        views[m.group_id].member_object_ids.append(m.object_id)
    return [views[g.id] for g in groups]


async def get_group(db: AsyncSession, customer_code: str, group_id: str) -> NotificationGroup | None:
    try:
        key = uuid.UUID(str(group_id))
    except ValueError:
        return None
    return await db.scalar(select(NotificationGroup).where(
        NotificationGroup.customer_code == customer_code, NotificationGroup.id == key))


async def customer_channels(db: AsyncSession, customer_code: str) -> list[CustomerNotificationChannel]:
    return list((await db.execute(
        select(CustomerNotificationChannel).where(CustomerNotificationChannel.customer_code == customer_code)
        .order_by(CustomerNotificationChannel.name))).scalars())


async def set_group(db: AsyncSession, customer_code: str, *, group_id: str | None, name: str, topics, min_severity,
                    channel_ids, member_object_ids, actor_object_id: str, now: datetime,
                    max_per_hour=None, sites: GroupSites | None = None) -> NotificationGroup:
    """Make or change a group with its channels, members and sites; ValueError for a bad field
    or a channel that is not the customer's. A cap left out keeps the group's own (5 for a new
    one); sites left out keep the group's own (every site for a new one). Who may choose which
    sites is the command's to check, because it knows the person.

    (None, "Stock", ["advisory:stock"], "medium", [ch1], ["u-1"], max_per_hour=3) -> a new group ; (id, ...) -> changed
    """
    # Step 1: Check every field before touching anything, so a half-made group never lingers
    clean_name = name.strip()[:80]
    if not clean_name:
        raise ValueError("a group needs a name")
    clean_topics = routing.clean_topics(topics)
    severity = routing.clean_severity(min_severity)
    cap = routing.clean_cap(max_per_hour) if max_per_hour is not None else None
    own = {c.id for c in await customer_channels(db, customer_code)}
    wanted_channels: list[uuid.UUID] = []
    for raw in channel_ids or []:
        try:
            key = uuid.UUID(str(raw))
        except ValueError:
            raise ValueError(f"channel {raw!r} is not a channel id")
        if key not in own:
            raise ValueError(f"channel {raw!r} is not one of this customer's channels")
        wanted_channels.append(key)
    members = sorted({str(m).strip() for m in (member_object_ids or []) if str(m).strip()})
    # Step 2: Write the group, then its channels and members afresh, so an edit is one shape
    if group_id:
        group = await get_group(db, customer_code, group_id)
        if group is None:
            raise ValueError("that group no longer exists")
        group.name, group.topics, group.min_severity, group.updated_at = clean_name, clean_topics, severity, now
        if cap is not None:
            group.max_per_hour = cap
        await db.execute(delete(NotificationGroupChannel).where(NotificationGroupChannel.group_id == group.id))
        await db.execute(delete(NotificationGroupMember).where(NotificationGroupMember.group_id == group.id))
    else:
        clash = await db.scalar(select(NotificationGroup).where(
            NotificationGroup.customer_code == customer_code, NotificationGroup.name == clean_name))
        if clash is not None:
            raise ValueError(f"a group named {clean_name!r} already exists")
        group = NotificationGroup(id=uuid.uuid4(), customer_code=customer_code, name=clean_name, topics=clean_topics,
                                  min_severity=severity, max_per_hour=cap if cap is not None else routing.CAP_DEFAULT,
                                  enabled=True, all_sites=True, created_by=actor_object_id, created_at=now, updated_at=now)
        db.add(group)
        await db.flush()
    # the group is approved for the company in use when it is made or changed (chunk 298)
    group.company = await scoped_data.company_for(db, customer_code) or group.company
    if sites is not None:
        group.all_sites = sites.all_sites
        await db.execute(delete(NotificationGroupSite).where(NotificationGroupSite.group_id == group.id))
        db.add_all([NotificationGroupSite(group_id=group.id, site_id=s) for s in sites.site_ids])
    db.add_all([NotificationGroupChannel(group_id=group.id, channel_id=c) for c in wanted_channels])
    db.add_all([NotificationGroupMember(group_id=group.id, object_id=m, added_by=actor_object_id, added_at=now)
                for m in members])
    await db.flush()
    return group


async def delete_group(db: AsyncSession, customer_code: str, group_id: str) -> NotificationGroup:
    """Remove a group for good (its channels and members go with it); ValueError when unknown."""
    group = await get_group(db, customer_code, group_id)
    if group is None:
        raise ValueError("that group no longer exists")
    await db.delete(group)
    await db.flush()
    return group


async def set_membership(db: AsyncSession, customer_code: str, group_id: str, object_id: str, *, join: bool,
                         actor_object_id: str, now: datetime) -> NotificationGroup:
    """A person joins or leaves a group; ValueError when the group is unknown."""
    group = await get_group(db, customer_code, group_id)
    if group is None:
        raise ValueError("that group no longer exists")
    row = await db.scalar(select(NotificationGroupMember).where(
        NotificationGroupMember.group_id == group.id, NotificationGroupMember.object_id == object_id))
    if join and row is None:
        db.add(NotificationGroupMember(group_id=group.id, object_id=object_id, added_by=actor_object_id, added_at=now))
    if not join and row is not None:
        await db.delete(row)
    await db.flush()
    return group


async def takers(db: AsyncSession, customer_code: str, topic: str, severity: str, *,
                 advisory_id: uuid.UUID | None = None) -> list[GroupView]:
    """The enabled groups that take a finding of this topic and severity, by name; the cap then
    decides which of them still have room (step 13). With `advisory_id`, only the groups whose
    sites that advisory's place belongs to (program step 3).

    (a London stock gap; groups "BRI · Stock" and "All sites · Ops") -> ["All sites · Ops"] ;
    (a Brighton one) -> both
    """
    views = [v for v in await list_groups(db, customer_code, include_disabled=False)
             if routing.admits(list(v.group.topics or []), v.group.min_severity, topic, severity)]
    if advisory_id is None:
        return views
    return [v for v in views if await _reaches(db, customer_code, v, advisory_id)]


async def _reaches(db: AsyncSession, customer_code: str, view: GroupView, advisory_id: uuid.UUID) -> bool:
    """Whether an advisory's place is one of a group's sites, by the rule that limits a person's
    reading, so a channel is never posted what its site's people could not open in the app."""
    if view.sites.all_sites:
        return True
    scope = await scoped_data.sites_scope(db, customer_code, all_sites=False, site_ids=view.sites.site_ids)
    return await scoped_data.can_read(db, scope, Advisory, advisory_id)


async def sites_of(db: AsyncSession, customer_code: str, group_id, *,
                   include_disabled: bool = False) -> GroupSites | None:
    """The sites of one enabled group, or None when it is gone or switched off (a switched-off
    one counts with `include_disabled`, for deciding who may change it).

    ("BRI · Stock") -> GroupSites(False, ("BRI",)) ; (an unknown id) -> None
    """
    if not group_id:
        return None
    for view in await list_groups(db, customer_code, include_disabled=include_disabled):
        if str(view.group.id) == str(group_id):
            return view.sites
    return None


async def routes_for(db: AsyncSession, customer_code: str, topic: str, severity: str) -> Route:
    """The channels and the people that take a finding of this topic and severity, across every
    enabled group; empty when no group takes it (so nothing goes out).

    ("advisory:stock", "high" with a Stock group on ch1 with u-1) -> Route(("<id>",), ("Stock",), ("ch1",), ("u-1",))
    """
    return route_of(await takers(db, customer_code, topic, severity))


async def group_route(db: AsyncSession, customer_code: str, group_id) -> Route:
    """One named group's channels and members (a schedule's target), or empty when it is gone or off."""
    if not group_id:
        return Route()
    views = [v for v in await list_groups(db, customer_code, include_disabled=False) if str(v.group.id) == str(group_id)]
    if not views:
        return Route()
    v = views[0]
    return Route((str(v.group.id),), (v.display_name,), tuple(str(c) for c in v.channel_ids), tuple(v.member_object_ids))


async def groups_of(db: AsyncSession, customer_code: str, object_id: str) -> list[NotificationGroup]:
    """The groups a person belongs to, by name."""
    rows = (await db.execute(
        select(NotificationGroup).join(NotificationGroupMember, NotificationGroupMember.group_id == NotificationGroup.id)
        .where(NotificationGroup.customer_code == customer_code, NotificationGroupMember.object_id == object_id)
        .order_by(NotificationGroup.name))).scalars()
    return list(rows)


def group_payload(view: GroupView, channel_names: dict[uuid.UUID, str], hour_counts: dict[str, int] | None = None) -> dict:
    """One group as the Admin tab draws it, with its cap and this hour's counters (step 13)."""
    g = view.group
    counts = hour_counts or {}
    return {
        "id": str(g.id), "name": g.name, "display_name": view.display_name,
        "all_sites": view.sites.all_sites, "site_ids": list(view.sites.site_ids),
        "sites_label": routing.sites_label(view.sites.all_sites, view.sites.site_ids),
        "topics": list(g.topics or []), "min_severity": g.min_severity,
        "max_per_hour": int(g.max_per_hour or routing.CAP_DEFAULT),
        "sent_this_hour": int(counts.get("sent", 0)), "held_this_hour": int(counts.get("held", 0)),
        "enabled": g.enabled, "created_by": g.created_by,
        "channels": [{"id": str(c), "name": channel_names.get(c, "?")} for c in view.channel_ids],
        "members": list(view.member_object_ids),
        "created_at": g.created_at.astimezone(timezone.utc).isoformat() if g.created_at else None,
        "updated_at": g.updated_at.astimezone(timezone.utc).isoformat() if g.updated_at else None,
    }
