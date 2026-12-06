"""Check triggers as rows: which checks may have one, what a trigger may ask for (chunk 306c).

Owner, 6 Dec 2026: the four issue-based checks only; severity per trigger, High only by default; Any day
or Weekdays only; Notify me and Post to Teams independent, posting off by default, one eligible channel.
Every check here runs on the server, whatever the page offered. Used by commands.py, firing.py, mirror.py.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.persistence.models.teams_trigger import DAYS, SEVERITIES, TeamsTrigger
from app.persistence.models.tenant_site import TenantSite
from app.services import access, scoped_data
from app.services.checks import registry
from app.services.triggers import eligibility

#: The checks judged from an agent's issues: a new issue is the moment a trigger fires.
ISSUE_CHECKS: dict[str, registry.Check] = {c.id: c for c in registry.CHECKS if c.kind and c.agent}


def check_of(check_id: str) -> registry.Check | None:
    """The issue-based check of this id, or None.

    >>> check_of("counts_match").kind, check_of("data_arriving"), check_of("nope")
    ('count_gap', None, None)
    """
    return ISSUE_CHECKS.get(check_id)


def checks_of_kind(kind: str | None) -> list[str]:
    """The issue-based checks whose findings are issues of this kind.

    >>> checks_of_kind("chronic_short"), checks_of_kind(None)
    (['short_again'], [])
    """
    return [c.id for c in ISSUE_CHECKS.values() if kind and c.kind == kind]


def is_severe_enough(min_severity: str, severity: str | None) -> bool:
    """Whether an issue's severity meets a trigger's choice; low never does.

    >>> is_severe_enough("high", "high"), is_severe_enough("high", "medium"), is_severe_enough("medium", "medium")
    (True, False, True)
    >>> is_severe_enough("medium", "low")
    False
    """
    return severity == "high" or (min_severity == "medium" and severity == "medium")


@dataclass(frozen=True)
class Wanted:
    """A trigger as a command asks for it, checked."""

    check_id: str
    min_severity: str
    days: str
    all_sites: bool
    site_ids: tuple[str, ...]
    notify_me: bool
    channel_id: uuid.UUID | None
    enabled: bool


async def own_trigger(db: AsyncSession, customer_code: str, object_id: str, trigger_id) -> TeamsTrigger:
    """The sender's own trigger, or ValueError: nobody changes another person's trigger."""
    try:
        row = await db.get(TeamsTrigger, uuid.UUID(str(trigger_id)))
    except (TypeError, ValueError):
        row = None
    if row is None or row.customer_code != customer_code:
        raise ValueError("that trigger no longer exists")
    if row.owner_object_id != object_id:
        raise ValueError("this trigger belongs to someone else")
    return row


async def _wanted_sites(db: AsyncSession, record: access.AccessRecord, payload: dict) -> tuple[bool, tuple[str, ...]]:
    """The sites asked for, inside what the person sees; their own scope when none is named."""
    all_sites, site_ids = payload.get("all_sites"), payload.get("site_ids")
    # Step 1: Nothing named means the person's own scope, never wider
    if all_sites is None and site_ids is None:
        return (True, ()) if record.all_sites else (False, tuple(sorted(record.site_ids)))
    if all_sites:
        if not record.all_sites:
            raise ValueError("a trigger for every site is made by someone who may see every site")
        return True, ()
    wanted = tuple(sorted({str(s).strip() for s in (site_ids or []) if str(s).strip()}))
    if not wanted:
        raise ValueError("a trigger needs at least one site, or every site")
    # Step 2: Each site must exist and be one the person sees, otherwise a Brighton supervisor could
    # be told about London
    known = {s.site_id: s.name for s in (await db.execute(select(TenantSite).where(
        TenantSite.customer_code == record.customer_code))).scalars()}
    for site in wanted:
        if site not in known:
            raise ValueError(f"there is no site {site}")
        if not record.all_sites and site not in record.site_ids:
            raise ValueError(f"you may not make a trigger for {known[site]}")
    return False, wanted


async def wanted(db: AsyncSession, record: access.AccessRecord, payload: dict, *,
                 current: TeamsTrigger | None) -> tuple[Wanted, str]:
    """The trigger a trigger_set asks for and the company it is made in, or ValueError naming why not.

    (Sam of BRI: counts_match, high, any day, Notify me) -> Wanted(...), "915" ;
    (check data_arriving) -> ValueError ; (neither Notify me nor a channel) -> ValueError
    """
    # Step 1: The check, the severity and the days, each from its short list
    check_id = str(payload.get("check_id") or (current.check_id if current else "")).strip()
    if check_of(check_id) is None:
        raise ValueError("a trigger is for one of the four checks that find issues")
    min_severity = str(payload.get("min_severity") or (current.min_severity if current else "high"))
    if min_severity not in SEVERITIES:
        raise ValueError("severity is High only or Medium or higher")
    days = str(payload.get("days") or (current.days if current else "any"))
    if days not in DAYS:
        raise ValueError("days are Any day or Weekdays only")
    # Step 2: The company in use and the sites, inside the person's own scope
    company = await scoped_data.company_for(db, record.customer_code)
    if company is None:
        raise ValueError("this data space has no company in use")
    if current is not None and payload.get("all_sites") is None and payload.get("site_ids") is None:
        all_sites, site_ids = current.all_sites, tuple(current.site_ids or ())
    else:
        all_sites, site_ids = await _wanted_sites(db, record, payload)
    # Step 3: Where it tells: at least one of the two, and a channel only one the person may post to now
    notify_me = bool(payload.get("notify_me", current.notify_me if current else True))
    raw_channel = payload["channel_id"] if "channel_id" in payload else (current.channel_id if current else None)
    channel_id = None
    if raw_channel:
        try:
            channel_id = uuid.UUID(str(raw_channel))
        except ValueError:
            raise ValueError("channel_id is not a channel id")
        problem = await eligibility.channel_problem(db, record.customer_code, record.object_id, channel_id,
                                                    company=company, site_ids=None if all_sites else list(site_ids))
        if problem:
            raise ValueError(f"you cannot post this trigger there: {problem}")
    if not notify_me and channel_id is None:
        raise ValueError("choose Notify me, Post to Teams or both")
    enabled = bool(payload.get("enabled", current.enabled if current else True))
    return Wanted(check_id, min_severity, days, all_sites, site_ids, notify_me, channel_id, enabled), company


def sentence(trigger: TeamsTrigger) -> str:
    """The trigger in words, for a notice that must not carry the result.

    >>> sentence(TeamsTrigger(check_id="counts_match", min_severity="high"))
    'When Counts match the system finds a High issue'
    """
    check = check_of(trigger.check_id)
    level = "a High" if trigger.min_severity == "high" else "a Medium or higher"
    return f"When {check.name if check else trigger.check_id} finds {level} issue"
