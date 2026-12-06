"""The watchlist rows (stage D, step 14): adding a watch under the limit (or finding the one that
exists), ending and resuming one, the alert rule, the events of a status change with their seen
flag, the "Not now" answers, and the claim the tick makes. From chunk 313 a watch is kept per
site: the limit is ten per site and the event reads take the view's site (site_scope.py). Used by
runner.py, commands.py, mirror.py and suggest.py.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import func, or_, select, text, true, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.persistence.models.watch import KINDS, Watch, WatchEvent, WatchNotNow
from app.services import access
from app.services.watchlist import registry, site_scope
from app.settings import settings

NOT_NOW_HOURS = 24


class Full(Exception):
    """The person watches the limit at a site already; carries that site's watches quietest first
    for the swap, and the site (None for a list without one)."""

    def __init__(self, watches: list[Watch], limit: int, site_id: str | None = None):
        super().__init__(f"you watch {limit} things already")
        self.watches, self.limit, self.site_id = watches, limit, site_id


def _key(raw) -> uuid.UUID | None:
    try:
        return uuid.UUID(str(raw))
    except (ValueError, TypeError, AttributeError):
        return None


async def _company(db: AsyncSession, customer_code: str) -> tuple[str | None, Any]:
    """The company a new watch is stamped with, and the condition that keeps a person's list
    inside it (chunk 290). A watch stored without a company is always the person's.

    (701 the one enabled company) -> ("701", company is 701 or none) ; (no company recorded for
    the space) -> (None, every watch) ; (recorded, but none or two enabled) -> (None, those
    without a company only)
    """
    enabled, recorded = await access.company_census(db, customer_code)
    if not recorded:
        return None, true()
    if len(enabled) == 1:
        return enabled[0], or_(Watch.company.is_(None), Watch.company == enabled[0])
    return None, Watch.company.is_(None)


async def active_for_owner(db: AsyncSession, customer_code: str, owner_object_id: str) -> list[Watch]:
    """The person's active watches within the enabled company, newest first."""
    _, in_company = await _company(db, customer_code)
    return list((await db.execute(select(Watch).where(
        Watch.customer_code == customer_code, Watch.owner_object_id == owner_object_id, Watch.status == "active",
        in_company).order_by(Watch.created_at.desc()))).scalars())


async def get(db: AsyncSession, customer_code: str, watch_id) -> Watch | None:
    key = _key(watch_id)
    if key is None:
        return None
    return await db.scalar(select(Watch).where(Watch.customer_code == customer_code, Watch.id == key))


async def find_active(db: AsyncSession, customer_code: str, owner_object_id: str, kind: str, entity_id: str,
                      site_id: str | None) -> Watch | None:
    """The person's active watch on this thing at this site within the enabled company, or None.
    A product, location or zone is matched on its site exactly, so an old no-site watch and a
    Brighton one are two; a delivery, route or fill rate takes its site from the data, so an old
    watch stored without one is still the same thing (chunk 313).

    (a watch on D-100 added under 701, 702 enabled now) -> None ; (701 enabled) -> that watch ;
    (33330 watched at BRI, asked for LON) -> None ; (D-100 stored with no site, asked for BRI) -> that watch
    """
    _, in_company = await _company(db, customer_code)
    same_site = Watch.site_id.is_not_distinct_from(site_id)
    if kind not in site_scope.VIEW_SITE_KINDS:
        same_site = or_(same_site, Watch.site_id.is_(None))
    return await db.scalar(select(Watch).where(
        Watch.customer_code == customer_code, Watch.owner_object_id == owner_object_id, Watch.kind == kind,
        Watch.entity_id == entity_id, same_site, Watch.status == "active", in_company)
        .order_by(Watch.site_id.is_(None), Watch.company.asc().nulls_last()).limit(1))


async def used_by_site(db: AsyncSession, customer_code: str, owner_object_id: str, site_ids: list[str]) -> dict[str, int]:
    """How many of each site's ten places the person's active watches take.

    (watches [33330 at BRI, 33330 at LON, old 40001], [BRI, LON]) -> {"BRI": 2, "LON": 2}
    """
    watches = await active_for_owner(db, customer_code, owner_object_id)
    return {site: site_scope.used_at(watches, site) for site in site_ids}


async def _first_full_site(db: AsyncSession, customer_code: str, owner_object_id: str, sites: tuple[str, ...],
                           limit: int) -> str | None:
    """The first of the sites where the person already uses every place, or None.

    ((BRI, LON), BRI 10 used, LON 2) -> "BRI" ; ((LON,), LON 2) -> None ; (()) -> None
    """
    if not sites:
        return None
    used = await used_by_site(db, customer_code, owner_object_id, list(sites))
    return next((site for site in sites if used[site] >= limit), None)


async def quietest_first(db: AsyncSession, customer_code: str, owner_object_id: str, *, now: datetime,
                         site_id: str | None = None) -> list[Watch]:
    """The person's active watches with the least to say first: fewest events in the last week,
    then the one that changed longest ago (never changed first), then the oldest. With a site,
    only the watches that take one of that site's places."""
    week = now - timedelta(days=7)
    _, in_company = await _company(db, customer_code)
    recent = (select(WatchEvent.watch_id, func.count().label("n"))
              .where(WatchEvent.customer_code == customer_code, WatchEvent.owner_object_id == owner_object_id,
                     WatchEvent.at >= week).group_by(WatchEvent.watch_id).subquery())
    rows = (await db.execute(
        select(Watch, func.coalesce(recent.c.n, 0)).outerjoin(recent, recent.c.watch_id == Watch.id)
        .where(Watch.customer_code == customer_code, Watch.owner_object_id == owner_object_id, Watch.status == "active",
               in_company)
        .order_by(func.coalesce(recent.c.n, 0), Watch.last_changed_at.asc().nulls_first(), Watch.created_at))).all()
    return [row[0] for row in rows if site_scope.in_view(row[0], site_id)]


async def add(db: AsyncSession, customer_code: str, *, owner_object_id: str, owner_name: str | None, kind: str,
              entity_id: str, entity_ref: dict[str, Any], label: str, site_id: str | None, alert: dict[str, Any],
              until: datetime | None, via: str, now: datetime,
              notify_bell: bool = True) -> tuple[Watch, bool]:
    """Add a watch for a person, or find the active one they already have for the same thing at
    the same site; (watch, whether it is new). Full when one of the watch's sites is at the limit.

    (first "D-48213") -> (watch, True) ; (again) -> (same watch, False) ; (11th thing at BRI) -> Full(BRI) ;
    (33330 at LON while BRI watches it) -> (new watch, True)
    """
    if kind not in KINDS:
        raise ValueError(f"kind must be one of {', '.join(KINDS)}")
    # Step 1: One person adds under one lock, so two taps at once cannot both see nine watches
    # and both land an eleventh
    await db.execute(text("SELECT pg_advisory_xact_lock(hashtext(:k))"), {"k": f"watch:{customer_code}:{owner_object_id}"})
    existing = await find_active(db, customer_code, owner_object_id, kind, entity_id, site_id)
    if existing is not None:
        return existing, False
    # Step 2: The ten places are counted per site (chunk 313), so a full Brighton list offers
    # Brighton's watches to swap and leaves London's ten alone
    limit = int(settings.teams_watches_limit)
    sites = site_scope.sites_for(kind, site_id, entity_ref)
    full_site = await _first_full_site(db, customer_code, owner_object_id, sites, limit)
    if full_site is not None:
        raise Full(await quietest_first(db, customer_code, owner_object_id, now=now, site_id=full_site), limit, full_site)
    # Step 3: Insert under the partial unique index, so even a second process adding the same
    # thing at the same moment ends with one row, which both then read back
    # The watch is stamped with the enabled company, because the thing it names is that company's
    company, _ = await _company(db, customer_code)
    values = dict(id=uuid.uuid4(), customer_code=customer_code, owner_object_id=owner_object_id, owner_name=owner_name,
                  company=company, kind=kind, entity_id=entity_id, entity_ref=dict(entity_ref or {}), label=label[:200], site_id=site_id,
                  alert=dict(alert), notify_bell=bool(notify_bell), status="active", until=until, next_check_at=now, change_count=0,
                  created_via=via, created_at=now, updated_at=now)
    stmt = insert(Watch).values(**values).on_conflict_do_nothing(
        index_elements=["customer_code", "owner_object_id", "company", "site_id", "kind", "entity_id"],
        index_where=text("status = 'active'"))
    await db.execute(stmt)
    watch = await find_active(db, customer_code, owner_object_id, kind, entity_id, site_id)
    if watch is None:
        raise ValueError("the watch could not be added")
    return watch, watch.id == values["id"]


def end(watch: Watch, reason: str, *, now: datetime) -> None:
    """Close a watch for good with the reason; its place is free from now."""
    watch.status, watch.ended_reason, watch.ended_at, watch.updated_at = "ended", reason, now, now
    watch.next_check_at = None


async def resume(db: AsyncSession, watch: Watch, *, now: datetime) -> None:
    """Reopen an ended watch (a receipt's Undo); ValueError when the same thing is watched again
    at its site meanwhile, or one of its sites is full again."""
    clash = await find_active(db, watch.customer_code, watch.owner_object_id, watch.kind, watch.entity_id, watch.site_id)
    if clash is not None and clash.id != watch.id:
        raise ValueError("you are already watching it again")
    limit = int(settings.teams_watches_limit)
    if await _first_full_site(db, watch.customer_code, watch.owner_object_id, site_scope.sites_of(watch), limit) is not None:
        raise ValueError("your watchlist is full again")
    watch.status, watch.ended_reason, watch.ended_at, watch.updated_at = "active", None, None, now
    watch.next_check_at = now


def set_alert(watch: Watch, alert: dict[str, Any], *, until: datetime | None, now: datetime) -> None:
    watch.alert, watch.until, watch.updated_at, watch.next_check_at = dict(alert), until, now, now


async def record_event(db: AsyncSession, watch: Watch, *, old: str | None, new: str, summary: str,
                       value: dict[str, Any] | None, is_alert: bool, now: datetime) -> WatchEvent:
    """One status change: the ledger line and the watch's own stamp, in the caller's transaction,
    so a restart repeats nothing (the status is persisted with the line)."""
    watch.change_count = int(watch.change_count or 0) + 1
    watch.last_status, watch.last_changed_at, watch.updated_at = new, now, now
    event = WatchEvent(id=uuid.uuid4(), customer_code=watch.customer_code, watch_id=watch.id,
                       owner_object_id=watch.owner_object_id, seq=watch.change_count, at=now, old_status=old,
                       new_status=new, is_alert=is_alert, summary=summary, value=value,
                       site_id=watch.site_id, company=watch.company)
    db.add(event)
    return event


async def _events_with_watch(db: AsyncSession, customer_code: str, owner_object_id: str, *conditions,
                             view_site: str | None, limit: int | None = None) -> list[tuple[WatchEvent, Watch]]:
    """The person's events matching the conditions, newest first, each with its watch, kept to
    the ones the view lists (by their watch's site, site_scope.in_view).

    (events of 33330 at BRI and LON, view "BRI") -> [(BRI event, BRI watch)] ; (view None) -> both
    """
    q = (select(WatchEvent, Watch).join(Watch, Watch.id == WatchEvent.watch_id)
         .where(WatchEvent.customer_code == customer_code, WatchEvent.owner_object_id == owner_object_id, *conditions)
         .order_by(WatchEvent.at.desc()))
    if limit is not None and view_site is None:
        q = q.limit(limit)
    rows = [(e, w) for e, w in (await db.execute(q)).all() if site_scope.in_view(w, view_site)]
    return rows[:limit] if limit is not None else rows


async def events_since(db: AsyncSession, customer_code: str, owner_object_id: str, since: datetime, *,
                       limit: int = 200, view_site: str | None = None) -> list[WatchEvent]:
    """The person's events since the moment, newest first; with a site, those of the watches
    that site's view lists.

    (events of 33330 at BRI and at LON, view "BRI") -> [the BRI one] ; (view None) -> both
    """
    rows = await _events_with_watch(db, customer_code, owner_object_id, WatchEvent.at >= since,
                                    view_site=view_site, limit=limit)
    return [e for e, _ in rows]


async def unseen_count(db: AsyncSession, customer_code: str, owner_object_id: str, *, view_site: str | None = None) -> int:
    """How many of the person's changes are unseen, in the view of a site or of All sites.

    (1 unseen change at LON, view "BRI") -> 0 ; (view "LON" or None) -> 1
    """
    return len(await _events_with_watch(db, customer_code, owner_object_id, WatchEvent.seen_at.is_(None),
                                        view_site=view_site))


async def unseen_by_site(db: AsyncSession, customer_code: str, owner_object_id: str, site_ids: list[str]) -> dict[str, int]:
    """The unseen count each site's view shows, from one read.

    (1 unseen change at LON, [BRI, LON]) -> {"BRI": 0, "LON": 1}
    """
    rows = await _events_with_watch(db, customer_code, owner_object_id, WatchEvent.seen_at.is_(None), view_site=None)
    return {site: sum(1 for _, w in rows if site_scope.in_view(w, site)) for site in site_ids}


async def mark_seen(db: AsyncSession, customer_code: str, owner_object_id: str, event_ids, *, now: datetime,
                    view_site: str | None = None) -> int:
    """Mark the named events seen, or every unseen one the view lists when none are named; how
    many changed.

    (no ids, view "BRI", 1 unseen change at LON) -> 0 ; (no ids, view None) -> 1
    """
    keys = [k for k in (_key(e) for e in (event_ids or [])) if k is not None]
    if event_ids and not keys:
        return 0
    # Step 1: A site's view marks only the changes it lists, so opening Brighton never clears
    # London's red count
    conditions = [WatchEvent.seen_at.is_(None)] + ([WatchEvent.id.in_(keys)] if keys else [])
    rows = await _events_with_watch(db, customer_code, owner_object_id, *conditions, view_site=view_site)
    if not rows:
        return 0
    # Step 2: Mark them by id in one statement, still only the unseen ones, so a second tab
    # marking at the same moment counts nothing twice
    result = await db.execute(update(WatchEvent).where(
        WatchEvent.id.in_([e.id for e, _ in rows]), WatchEvent.seen_at.is_(None)).values(seen_at=now))
    return int(result.rowcount or 0)


async def not_now(db: AsyncSession, customer_code: str, owner_object_id: str, kind: str, entity_id: str, *,
                  now: datetime, hours: float = NOT_NOW_HOURS) -> datetime:
    """Remember a "Not now" for a thing until the window passes; when it ends."""
    until = now + timedelta(hours=hours)
    stmt = insert(WatchNotNow).values(customer_code=customer_code, owner_object_id=owner_object_id, kind=kind,
                                      entity_id=entity_id, until=until)
    await db.execute(stmt.on_conflict_do_update(
        index_elements=["customer_code", "owner_object_id", "kind", "entity_id"], set_={"until": until}))
    return until


async def is_not_now(db: AsyncSession, customer_code: str, owner_object_id: str, kind: str, entity_id: str, *,
                     now: datetime) -> bool:
    until = await db.scalar(select(WatchNotNow.until).where(
        WatchNotNow.customer_code == customer_code, WatchNotNow.owner_object_id == owner_object_id,
        WatchNotNow.kind == kind, WatchNotNow.entity_id == entity_id))
    return until is not None and until > now


async def claim_due(db: AsyncSession, *, now: datetime, customer_code: str | None = None, limit: int = 1000) -> list[Watch]:
    """The active watches whose check is due, locked for this tick (a second consumer skips them)."""
    q = select(Watch).where(Watch.status == "active", (Watch.next_check_at.is_(None)) | (Watch.next_check_at <= now))
    if customer_code is not None:
        q = q.where(Watch.customer_code == customer_code)
    return list((await db.execute(q.order_by(Watch.next_check_at.asc().nulls_first()).limit(limit)
                                  .with_for_update(skip_locked=True))).scalars())


async def owners_with_watches(db: AsyncSession, customer_code: str) -> list[str]:
    """Everyone of a customer with an active watch or an event today, so their rows get rewritten."""
    rows = (await db.execute(select(Watch.owner_object_id).where(
        Watch.customer_code == customer_code, Watch.status == "active").distinct())).scalars()
    return sorted(set(rows))


async def customers_with_watches(db: AsyncSession) -> list[str]:
    rows = (await db.execute(select(Watch.customer_code).where(Watch.status == "active").distinct())).scalars()
    return sorted(set(rows))


def cadence_of(kind: str) -> timedelta:
    return timedelta(seconds=registry.CADENCE_SECONDS.get(kind, 300))
