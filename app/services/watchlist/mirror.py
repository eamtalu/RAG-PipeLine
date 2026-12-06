"""The rows the edge reads for the watchlist (stage D, step 14): `USER#<id>#WATCHES` per person
(their watches as cards, today's events with their seen flags, the unseen count, the places used,
the Suggested box; from chunk 313 each card and event says which sites it belongs to, and the row
carries the places used, the unseen count and the suggestion of each site's view, so the edge
answers a site's view from the one row) and `WATCHABLES` per customer (what can be watched right now, for the search
and the eye toggle: open deliveries, routes, sites, zones, locations, items). Rewritten by the
watches loop (the person's row after every tick that touched them, everything once a minute) and
after every command.
"""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.persistence.models.watch import Watch
from app.persistence.repositories.customer_repository import get_customer_timezone
from app.services import access
from app.services.teams import scope_label, signal_release
from app.services import scoped_data
from app.services.teams.mirror import ChangeTracker, MirrorWriter, envelope, write_if_changed, write_company_row
from app.services.teams.sites import company_reader
from app.services.teams.sites import list_sites
from app.services.watchlist import readers, registry, site_scope, store, suggest
from app.settings import settings

logger = logging.getLogger(__name__)

LEVEL_ORDER = {"high": 0, "medium": 1, "fine": 2}


def _iso(at: datetime | None) -> str | None:
    return at.astimezone(timezone.utc).isoformat() if at else None


def ends_text(watch: Watch, tz: ZoneInfo) -> str:
    """How a watch ends, in the card's words.

    (delivery) -> "stops by itself once it has gone" ; (until 20 Nov) -> "until Fri 20 Nov" ;
    (until 2 Dec) -> "until Wed 2 Dec", not "02" ; (route) -> ""
    """
    if watch.until is not None:
        at = watch.until.astimezone(tz)
        return f"until {at:%a} {at.day} {at:%b}"
    if watch.kind == "delivery":
        return "stops by itself once it has gone"
    return ""


def site_fields(watch: Watch) -> dict:
    """Which views list a watch, as the edge filters on it (chunk 313): the sites it is about,
    whether it is an old one with no site (listed everywhere), whether it is the whole customer's.

    (product at BRI) -> {"site_ids": ["BRI"], "needs_site": False, "all_sites": False} ;
    (old product) -> {"site_ids": [], "needs_site": True, ...} ; (fill rate of all) -> {..., "all_sites": True}
    """
    return {"site_ids": list(site_scope.sites_of(watch)), "needs_site": site_scope.needs_site(watch),
            "all_sites": site_scope.is_all_sites(watch)}


def card(watch: Watch, tz: ZoneInfo, *, names: dict[str, str] | None = None) -> dict:
    """One watch as the Watchlist tab draws it, with the label of what it is about (chunk 297):
    its company, and its site when it has one; and the views that list it (chunk 313).

    (a watch on a Brighton delivery of 915) -> {..., "scope_label": "Company 915 · Brighton", "site_ids": ["BRI"]}
    """
    status = watch.last_status
    return {
        "company": watch.company,
        "scope_label": scope_label.text(watch.company, [watch.site_id] if watch.site_id else None,
                                        names=names or {}),
        "id": str(watch.id), "kind": watch.kind, "kind_label": registry.LABELS.get(watch.kind, watch.kind),
        "entity_id": watch.entity_id, "label": watch.label, "site_id": watch.site_id, **site_fields(watch),
        "status": status, "status_text": registry.status_text(status), "level": registry.level_of(status),
        "value": dict(watch.last_value or {}), "summary": watch.last_summary or "not checked yet",
        "alert": dict(watch.alert or {}), "alert_text": registry.alert_text(watch.kind, watch.alert or {}),
        "watching_since": _iso(watch.created_at), "checked_at": _iso(watch.last_checked_at),
        "changed_at": _iso(watch.last_changed_at), "until": _iso(watch.until), "ends_text": ends_text(watch, tz),
        "created_via": watch.created_via, "notify_bell": bool(watch.notify_bell),
    }


def sort_key(c: dict) -> tuple:
    return (LEVEL_ORDER.get(c["level"], 2), -(datetime.fromisoformat(c["changed_at"]).timestamp() if c["changed_at"] else 0),
            c["label"].lower())


async def _suggestion(db: AsyncSession, customer_code: str, record: access.AccessRecord | None, *, now: datetime,
                      view_site: str | None, has_room: bool) -> dict | None:
    """The Suggested box of one view: none without an active record or a free place, or on failure.

    (Olu, view "BRI", 2 of 10 used) -> {"entity_id": "33330", "site_id": "BRI", ...} ; (10 of 10 used) -> None
    """
    if record is None or not record.is_active or not has_room:
        return None
    try:
        return await suggest.suggestion_for(db, customer_code, record, now=now, view_site=view_site)
    except Exception:
        logger.warning("no suggestion for %s", record.object_id, exc_info=True)
        return None


def _event_line(e, watch: Watch | None) -> dict:
    """One change as "What changed today" draws it, with the views that list it (its watch's).

    (event of 33330 at LON) -> {..., "label": "Penne · 33330", "site_ids": ["LON"], "needs_site": False}
    """
    return {
        "id": str(e.id), "at": _iso(e.at), "watch_id": str(e.watch_id),
        "kind": watch.kind if watch else None, "label": watch.label if watch else "?",
        "old_status": e.old_status, "new_status": e.new_status, "status_text": registry.status_text(e.new_status),
        "level": registry.level_of(e.new_status), "summary": e.summary, "is_alert": e.is_alert,
        "seen": e.seen_at is not None, "site_id": e.site_id,
        **(site_fields(watch) if watch else {"site_ids": [e.site_id] if e.site_id else [], "needs_site": False,
                                             "all_sites": False}),
    }


async def user_payload(db: AsyncSession, customer_code: str, owner_object_id: str, *, now: datetime | None = None,
                       tz: ZoneInfo | None = None, view_site: str | None = None) -> dict:
    """The person's watchlist as the tab draws it: cards worst first, today's events, the unseen
    count, the places used, one suggestion; for one site's view, or All sites when `view_site`
    is None. All sites also carries each site's places used, unseen count and suggestion.

    (view "BRI") -> 33330 at BRI and the old no-site 40001, Brighton's changes, used 2 ;
    (view None) -> every watch, every change, used_by_site {"BRI": 2, "LON": 2}
    """
    now = now or datetime.now(timezone.utc)
    tz = tz or ZoneInfo(await get_customer_timezone(db, customer_code))
    view_site = site_scope.view_site_of(view_site)
    limit = int(settings.teams_watches_limit)
    # Step 1: The view's watches only, so a Brighton view never lists or counts London's
    everything = await store.active_for_owner(db, customer_code, owner_object_id)
    watches = [w for w in everything if site_scope.in_view(w, view_site)]
    names = await scope_label.site_names(db, customer_code)
    cards = sorted((card(w, tz, names=names) for w in watches), key=sort_key)
    # Step 2: Today's changes of the view, each named by its watch (an ended one is read again)
    since = registry.day_start(now, tz)
    events = await store.events_since(db, customer_code, owner_object_id, since, view_site=view_site)
    labels = {w.id: w for w in everything}
    missing = [e.watch_id for e in events if e.watch_id not in labels]
    if missing:
        for w in (await db.execute(select(Watch).where(Watch.id.in_(missing)))).scalars():
            labels[w.id] = w
    # Step 3: Each site's places, unseen count and suggestion, because the edge answers every
    # site's view from this one row (the person's own sites only)
    record = await access.access_record_for(db, customer_code, owner_object_id)
    sites = [s for s in names if record is not None and record.may_see(s)]
    used_by_site = {s: site_scope.used_at(everything, s) for s in sites}
    used = used_by_site[view_site] if view_site in used_by_site else len(watches)
    suggestion = await _suggestion(db, customer_code, record, now=now, view_site=view_site,
                                   has_room=used < limit if view_site else len(watches) < limit)
    suggestions_by_site = {} if view_site else {
        s: await _suggestion(db, customer_code, record, now=now, view_site=s, has_room=used_by_site[s] < limit)
        for s in sites}
    counts = {"high": 0, "medium": 0, "fine": 0}
    for c in cards:
        counts[c["level"]] = counts.get(c["level"], 0) + 1
    return {
        "as_of": now.isoformat(), "object_id": owner_object_id, "site_id": view_site, "limit": limit, "used": used,
        "counts": {"needs_look": counts["high"], "keep_an_eye": counts["medium"], "fine": counts["fine"]},
        "watches": cards,
        "events_today": [_event_line(e, labels.get(e.watch_id)) for e in events],
        "unseen": await store.unseen_count(db, customer_code, owner_object_id, view_site=view_site),
        "suggestion": suggestion,
        "used_by_site": used_by_site,
        "unseen_by_site": await store.unseen_by_site(db, customer_code, owner_object_id, sites),
        "suggestions_by_site": suggestions_by_site,
    }


async def mirror_user(db: AsyncSession, mirror: MirrorWriter, customer_code: str, owner_object_id: str, *,
                      tracker: ChangeTracker | None = None, now: datetime | None = None) -> bool:
    """Rewrite one person's row; whether it was written (unchanged rows are skipped)."""
    now = now or datetime.now(timezone.utc)
    payload = await user_payload(db, customer_code, owner_object_id, now=now)
    env = envelope("user_watches", customer_code, payload=payload, as_of=payload["as_of"], now=now.timestamp(),
                   user_id=owner_object_id)
    written = await write_if_changed(mirror, tracker, env, now=now.timestamp())
    # chunk 275: the row now holds today's events, so their Teams alerts may ring
    await signal_release.release_alerts(db, customer_code, kinds=signal_release.WATCH_KINDS,
                                        subject_ids=[e["id"] for e in payload["events_today"]])
    await db.commit()
    return written


async def watchables_payload(db: AsyncSession, customer_code: str, *, now: datetime | None = None,
                             tz: ZoneInfo | None = None) -> dict:
    """What can be watched right now, for the search box and the eye toggle; every entry carries
    the site that decides who may see it (None for things the records do not place)."""
    now = now or datetime.now(timezone.utc)
    tz = tz or ZoneInfo(await get_customer_timezone(db, customer_code))
    rows = await readers.open_rows(db, customer_code)
    deliveries = [{
        "entity_id": r.delivery_number, "label": f"{r.delivery_number} · {r.customer_name}" if r.customer_name else r.delivery_number,
        "detail": f"{registry.lines_words(int(r.lines_picked or 0), r.lines_expected, r.lines_confirmed, short=int(r.lines_short or 0))} · leaves {registry.when_words(r.departure_at, now, tz)}",
        "route": r.route, "tier": r.tier, "site_id": r.warehouse, "departure_date": r.departure_date.isoformat() if r.departure_date else None,
    } for r in rows]
    routes = sorted({r.route for r in rows if r.route})
    aggregates = await readers.route_aggregates(db, customer_code, routes, now.astimezone(tz).date())
    route_rows = [{
        "entity_id": route, "label": f"Route {route}",
        "detail": f"{registry.route_words(a['open'], a['by_tier'])} · {registry.lines_words(a['lines_picked'], a['lines_total'], None, short=a['lines_short'])}",
        "site_id": a["warehouses"][0] if len(a["warehouses"]) == 1 else None, "site_ids": a["warehouses"],
    } for route, a in ((r, aggregates[r]) for r in routes)]
    sites = await list_sites(db, customer_code)
    company = await readers.company_for(db, customer_code)
    measures = [{"entity_id": f"fill_rate:{s.site_id}", "label": f"Fill rate · {s.name}", "site_id": s.site_id,
                 "detail": f"{registry.pct((readers.fill_rate(customer_code, s.site_id, company=company) or {}).get('fill_rate'))} today so far"} for s in sites]
    zones = await readers.zone_locations(db, customer_code)
    zone_rows = [{"entity_id": z, "label": f"Zone {z}", "detail": f"{len(locs)} locations", "site_id": None} for z, locs in zones.items()]
    location_rows = [{"entity_id": loc, "label": f"Location {loc}", "detail": f"zone {z}", "zone": z, "site_id": None}
                     for z, locs in zones.items() for loc in locs]
    items = [{"entity_id": item, "label": f"{name} · {item}", "detail": "", "site_id": None}
             for item, name in sorted((await readers.item_names(db, customer_code)).items())]
    return {"as_of": now.isoformat(), "deliveries": deliveries, "routes": route_rows, "measures": measures,
            "zones": zone_rows, "locations": location_rows, "products": items}


async def mirror_watchables(db: AsyncSession, mirror: MirrorWriter, customer_code: str, *,
                            tracker: ChangeTracker | None = None, now: datetime | None = None) -> bool:
    now = now or datetime.now(timezone.utc)
    # what can be watched is listed inside the data space's enabled company (chunk 288)
    async with company_reader(db, customer_code) as reader:
        company = scoped_data.company_of(reader)
        payload = await watchables_payload(reader, customer_code, now=now)
    return await write_company_row(mirror, tracker, "watchables", customer_code, company=company, payload=payload,
                                   as_of=payload["as_of"], now=now.timestamp())


async def sweep_once(mirror: MirrorWriter, *, only: list[str] | None = None, tracker: ChangeTracker | None = None,
                     session_factory=None, now: datetime | None = None) -> dict[str, int]:
    """Rewrite every bound customer's WATCHABLES row and the row of everyone with a watch or an
    event today; rows written per customer."""
    from app.config.database import async_session
    from app.persistence.repositories.teams_repository import TeamsBindingRepository

    factory = session_factory or async_session
    now = now or datetime.now(timezone.utc)
    written: dict[str, int] = {}
    async with factory() as db:
        codes = list(only) if only is not None else sorted(
            {b.customer_code for b in await TeamsBindingRepository(db).list_all() if b.enabled})
        for code in codes:
            try:
                n = int(await mirror_watchables(db, mirror, code, tracker=tracker, now=now))
                tz = ZoneInfo(await get_customer_timezone(db, code))
                owners = set(await store.owners_with_watches(db, code))
                owners.update(await _owners_with_events_today(db, code, registry.day_start(now, tz)))
                for owner in sorted(owners):
                    n += int(await mirror_user(db, mirror, code, owner, tracker=tracker, now=now))
                written[code] = n
            except Exception:
                logger.exception("watch rows for %s not mirrored", code)
    return written


async def _owners_with_events_today(db: AsyncSession, customer_code: str, since: datetime) -> list[str]:
    from app.persistence.models.watch import WatchEvent

    rows = (await db.execute(select(WatchEvent.owner_object_id).where(
        WatchEvent.customer_code == customer_code, WatchEvent.at >= since).distinct())).scalars()
    return sorted(set(rows))


def watch_ids(payload: dict) -> set[uuid.UUID]:
    return {uuid.UUID(c["id"]) for c in payload.get("watches", [])}
