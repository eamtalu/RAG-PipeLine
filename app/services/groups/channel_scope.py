"""A Teams channel's scope, posters and dependencies (chunk 306a, Phase 4 Triggers).

Connecting a channel and choosing it as a destination are separate tasks (owner, 6 Dec 2026). Whoever
manages channels sets, in one step, the company and sites the channel may receive results about and
who may choose it (people or roles); a trigger or routine later only picks a channel it is eligible
for. A channel the web app uses is never turned off or removed from Teams, and one still in use is
never removed. Used by app/services/groups/commands.py and app/services/groups/mirror.py.
"""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.persistence.models.notification import (CustomerNotificationChannel, NotificationChannelPoster,
                                                 NotificationChannelSite)
from app.persistence.models.notification_group import NotificationGroup, NotificationGroupChannel
from app.persistence.models.task import TeamsTask
from app.persistence.models.teams_trigger import TeamsTrigger
from app.persistence.models.tenant_company import ENABLED, TenantCompany
from app.persistence.models.tenant_site import TenantSite
from app.services import access

POSTER_KINDS = ("person", "role")
WEB_APP_USE = "Web app alerts"


@dataclass(frozen=True)
class ChannelSites:
    """The sites a channel covers: every site, or the listed ones."""

    all_sites: bool
    site_ids: tuple[str, ...]


async def sites_of(db: AsyncSession, channel: CustomerNotificationChannel) -> ChannelSites:
    """The channel's sites as stored.

    (a channel for Brighton and London) -> ChannelSites(False, ("BRI", "LON")) ; (all sites) -> (True, ())
    """
    if channel.all_sites:
        return ChannelSites(True, ())
    rows = (await db.execute(select(NotificationChannelSite.site_id).where(
        NotificationChannelSite.channel_id == channel.id).order_by(NotificationChannelSite.site_id))).scalars()
    return ChannelSites(False, tuple(rows))


async def posters_of(db: AsyncSession, channel_id) -> list[tuple[str, str]]:
    """Who may choose the channel, as (kind, value) pairs.

    (#stock open to Supervisors and to Sam) -> [("person", "u-sam"), ("role", "supervisor")]
    """
    rows = (await db.execute(select(NotificationChannelPoster.kind, NotificationChannelPoster.value).where(
        NotificationChannelPoster.channel_id == channel_id).order_by(
        NotificationChannelPoster.kind, NotificationChannelPoster.value))).all()
    return [(kind, value) for kind, value in rows]


async def check_company(db: AsyncSession, customer_code: str, company) -> str | None:
    """The company a channel is set to, refused unless it is enabled in this data space; None clears it.

    (915, enabled here) -> "915" ; (920, not enabled here) -> ValueError ; ("") -> None
    """
    wanted = str(company or "").strip()
    if not wanted:
        return None
    state = await db.scalar(select(TenantCompany.state).where(
        TenantCompany.customer_code == customer_code, TenantCompany.company == wanted))
    if state != ENABLED:
        raise ValueError(f"company {wanted} is not enabled in this data space")
    return wanted


async def wanted_sites(db: AsyncSession, record: access.AccessRecord, payload: dict,
                       current: ChannelSites | None) -> ChannelSites | None:
    """The sites a channel_set asks for, refused past what the person may see; None keeps the stored ones.

    (Sam of BRI, site_ids [BRI]) -> (False, ("BRI",)) ; (Sam, [LON]) -> ValueError ; (nothing named) -> None
    """
    all_sites, site_ids = payload.get("all_sites"), payload.get("site_ids")
    if all_sites is None and site_ids is None:
        return None
    # Step 1: Every site only from someone who sees every site, unless the channel already had it,
    # because keeping a scope widens nothing
    if all_sites:
        if not record.all_sites and not (current is not None and current.all_sites):
            raise ValueError("a channel for every site is set by someone who may see every site")
        return ChannelSites(True, ())
    wanted = tuple(sorted({str(s).strip() for s in (site_ids or []) if str(s).strip()}))
    known = {s.site_id: s.name for s in (await db.execute(select(TenantSite).where(
        TenantSite.customer_code == record.customer_code))).scalars()}
    kept = set(current.site_ids) if current is not None and not current.all_sites else set()
    # Step 2: A site added must exist and be one the person sees, otherwise a Brighton supervisor
    # could open a channel to London's results
    for site in wanted:
        if site in kept:
            continue
        if site not in known:
            raise ValueError(f"there is no site {site}")
        if not record.all_sites and site not in record.site_ids:
            raise ValueError(f"you may not set a channel for {known[site]}")
    return ChannelSites(False, wanted)


async def wanted_posters(db: AsyncSession, customer_code: str, raw) -> list[tuple[str, str]] | None:
    """The posters a channel_set names, each an active person or an existing role; None keeps them.

    ([{"kind": "role", "value": "supervisor"}]) -> [("role", "supervisor")] ; (role "astronaut") -> ValueError
    """
    if raw is None:
        return None
    role_codes = set(await access.role_names(db, customer_code))
    out: set[tuple[str, str]] = set()
    for item in raw:
        kind = str((item or {}).get("kind") or "").strip()
        value = str((item or {}).get("value") or "").strip()
        if kind not in POSTER_KINDS or not value:
            raise ValueError("a poster is a person or a role")
        if kind == "role" and value not in role_codes:
            raise ValueError(f"there is no role {value}")
        if kind == "person":
            record = await access.access_record_for(db, customer_code, value)
            if record is None or not record.is_active:
                raise ValueError("that person has no active access")
        out.add((kind, value))
    return sorted(out)


async def store_scope(db: AsyncSession, channel_id, *, sites: ChannelSites | None,
                      posters: list[tuple[str, str]] | None) -> None:
    """Replace the channel's site and poster rows with what was asked; None leaves that part alone."""
    if sites is not None:
        await db.execute(delete(NotificationChannelSite).where(NotificationChannelSite.channel_id == channel_id))
        db.add_all([NotificationChannelSite(channel_id=channel_id, site_id=s) for s in sites.site_ids])
    if posters is not None:
        await db.execute(delete(NotificationChannelPoster).where(NotificationChannelPoster.channel_id == channel_id))
        db.add_all([NotificationChannelPoster(channel_id=channel_id, kind=k, value=v) for k, v in posters])


async def dependencies(db: AsyncSession, channel: CustomerNotificationChannel) -> list[str]:
    """What still uses a channel, in words for its manager; empty when nothing does.

    (support, web app alerts on) -> ["Web app alerts"] ; (night, used by the group Stock alerts)
    -> ["Legacy group Stock alerts"]
    """
    used: list[str] = [WEB_APP_USE] if channel.gets_web_alerts else []
    names = (await db.execute(select(NotificationGroup.name).join(
        NotificationGroupChannel, NotificationGroupChannel.group_id == NotificationGroup.id).where(
        NotificationGroupChannel.channel_id == channel.id).order_by(NotificationGroup.name))).scalars()
    used += [f"Legacy group {name}" for name in names]
    # chunk 306c: the triggers and scheduled reports that post here
    triggers = await db.scalar(select(func.count()).select_from(TeamsTrigger).where(
        TeamsTrigger.channel_id == channel.id)) or 0
    routines = await db.scalar(select(func.count()).select_from(TeamsTask).where(
        TeamsTask.target_channel_id == channel.id, TeamsTask.status != "stopped")) or 0
    if triggers:
        used.append(f"{triggers} trigger{'s' if triggers != 1 else ''}")
    if routines:
        used.append(f"{routines} scheduled report{'s' if routines != 1 else ''}")
    return used
