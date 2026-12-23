"""Whether a person may send a result to a Teams channel, asked right before every post (chunk 306c).

The owner, 6 Dec 2026: posting needs both the role permission "Post to Teams channels" and access to
that destination (the person or their role is on the channel's poster list), and the channel must be
switched on, for the same company, and cover every site the result is about; an All sites result goes
only to a channel for all sites. The same answer decides which channels a person may pick when making
a trigger or a routine. Used by app/services/triggers/ and app/services/tasks/.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.persistence.models.notification import CustomerNotificationChannel
from app.services import access
from app.services.groups import channel_scope
from app.services.teams import scope_label

POST = "post_to_teams_channels"


@dataclass(frozen=True)
class Eligible:
    """A channel a person may pick, with the words for its scope."""

    id: str
    name: str
    scope_label: str | None


def _may_post_by_list(record: access.AccessRecord, posters: list[tuple[str, str]]) -> bool:
    """Whether the person, or their role, is on the channel's poster list.

    >>> r = access.AccessRecord("c", "u-sam", "Sam", "supervisor", "Supervisor", "active", False, ("BRI",))
    >>> _may_post_by_list(r, [("role", "supervisor")]), _may_post_by_list(r, [("person", "u-ada")])
    (True, False)
    """
    return (("person", record.object_id) in posters) or (("role", record.role_code) in posters)


def reason_for_owner(detail: str) -> str:
    """The short reason a notice may carry: never a site, an item or a number from the result.

    >>> reason_for_owner("you no longer have access"), reason_for_owner("#bri does not cover London")
    ('you no longer have access', "the channel's settings or scope changed")
    >>> reason_for_owner("your role may no longer post to Teams channels")
    'your permission to post to Teams changed'
    """
    if detail == "you no longer have access":
        return detail
    if "role may no longer post" in detail or "no longer allowed to post" in detail:
        return "your permission to post to Teams changed"
    if detail.startswith("your access to") or detail.startswith("company "):
        return "your access changed"
    return "the channel's settings or scope changed"


async def person_problem(db: AsyncSession, customer_code: str, object_id: str) -> str | None:
    """Why a person may not post to any channel now, or None.

    (Sam, active, his role may post) -> None ; (Sam switched off) -> "you no longer have access"
    """
    record = await access.access_record_for(db, customer_code, object_id)
    if record is None or not record.is_active:
        return "you no longer have access"
    if not access.decide(record, POST).is_allowed:
        return "your role may no longer post to Teams channels"
    return None


async def channel_problem(db: AsyncSession, customer_code: str, object_id: str, channel_id, *,
                          company: str | None, site_ids) -> str | None:
    """Why this person may not post a result about `company` and `site_ids` to this channel, or None.

    `site_ids` None means All sites. Never names the result, only the reason.
    (Sam on #stock's list, #stock for 915 BRI+LON, a 915 Brighton result) -> None ;
    (a London result to a Brighton channel) -> "#bri does not cover London" ; (Sam taken off the list)
    -> "you are no longer allowed to post to #stock"
    """
    # Step 1: The person: active, and their role holds the permission
    problem = await person_problem(db, customer_code, object_id)
    if problem:
        return problem
    record = await access.access_record_for(db, customer_code, object_id)
    # Step 2: The channel: still there, switched on, and open to this person
    try:
        channel = await db.get(CustomerNotificationChannel, uuid.UUID(str(channel_id)))
    except (TypeError, ValueError):
        channel = None
    if channel is None or channel.customer_code != customer_code:
        return "the channel is no longer connected"
    if not channel.enabled:
        return f"{channel.name} is switched off"
    if not _may_post_by_list(record, await channel_scope.posters_of(db, channel.id)):
        return f"you are no longer allowed to post to {channel.name}"
    return await _scope_problem(db, customer_code, channel, company=company, site_ids=site_ids)


async def channel_scope_problem(db: AsyncSession, customer_code: str, channel_id, *,
                                company: str | None, site_ids) -> str | None:
    """Why this channel may not show a result about `company` and `site_ids` now, whoever posts
    it, or None: there, switched on, the same company and every site (chunk 418: a group's
    channel is checked for its own scope at every send).

    (#stock for 915 BRI+LON, a 915 Brighton result) -> None ; (#stock narrowed to London) ->
    "stock does not cover Brighton"
    """
    try:
        channel = await db.get(CustomerNotificationChannel, uuid.UUID(str(channel_id)))
    except (TypeError, ValueError):
        channel = None
    if channel is None or channel.customer_code != customer_code:
        return "the channel is no longer connected"
    if not channel.enabled:
        return f"{channel.name} is switched off"
    return await _scope_problem(db, customer_code, channel, company=company, site_ids=site_ids)


async def _scope_problem(db: AsyncSession, customer_code: str, channel, *, company: str | None,
                         site_ids) -> str | None:
    """Why the channel's company and sites do not cover the result, or None."""
    # Its scope covers the result: the same company and every site, because a card is one
    # whole that cannot be cut down for a channel's readers
    if not channel.company or channel.company != company:
        return f"{channel.name} is not for company {company}"
    sites = await channel_scope.sites_of(db, channel)
    if sites.all_sites:
        return None
    if site_ids is None:
        return f"{channel.name} does not cover every site"
    outside = [s for s in site_ids if s not in sites.site_ids]
    if outside:
        names = await scope_label.site_names(db, customer_code)
        return f"{channel.name} does not cover {', '.join(names.get(s, s) for s in outside)}"
    return None


async def eligible_channels(db: AsyncSession, customer_code: str, object_id: str, *,
                            company: str | None) -> list[Eligible]:
    """The channels this person may pick now, each with its scope; empty without the permission.

    (Sam, on #stock's list, #stock for 915 BRI+LON) -> [Eligible(id, "stock", "Company 915 · Brighton, London")]
    """
    if company is None or await person_problem(db, customer_code, object_id):
        return []
    record = await access.access_record_for(db, customer_code, object_id)
    names = await scope_label.site_names(db, customer_code)
    rows = (await db.execute(select(CustomerNotificationChannel).where(
        CustomerNotificationChannel.customer_code == customer_code, CustomerNotificationChannel.enabled.is_(True),
        CustomerNotificationChannel.company == company).order_by(CustomerNotificationChannel.name))).scalars().all()
    out: list[Eligible] = []
    for channel in rows:
        sites = await channel_scope.sites_of(db, channel)
        if not (sites.all_sites or sites.site_ids):
            continue
        if not _may_post_by_list(record, await channel_scope.posters_of(db, channel.id)):
            continue
        out.append(Eligible(str(channel.id), channel.name,
                            scope_label.text(company, None if sites.all_sites else list(sites.site_ids), names=names)))
    return out
