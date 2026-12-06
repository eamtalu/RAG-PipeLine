"""Which site a watch belongs to (chunk 313), the one rule every watchlist read and write uses.

A watch on a delivery, a one-site route, a site's fill rate, or a product, location or zone added
from a site's view belongs to that site. A route across warehouses belongs to each of them. The
whole customer's fill rate belongs to no single site and is listed under All sites only. A
product, location or zone stored before this chunk has no site; it is never given one silently,
so it is listed in every view and takes a place in every site's ten. Used by store.py, mirror.py,
suggest.py, runner.py, commands.py, ask_hooks.py and the Ask watch tools.
"""

from __future__ import annotations

from typing import Iterable, Protocol

from app.services.teams.sites import ALL_SITES_ID

#: The kinds whose site is the view's, not the data's; the others carry their site in the data.
VIEW_SITE_KINDS = ("product", "location", "zone")


class WatchLike(Protocol):
    kind: str
    site_id: str | None
    entity_ref: dict


def view_site_of(raw: object) -> str | None:
    """The single site a view or a command names, or None for All sites and no site.

    >>> view_site_of("BRI"), view_site_of(" LON "), view_site_of("all"), view_site_of(""), view_site_of(None)
    ('BRI', 'LON', None, None, None)
    """
    text = str(raw or "").strip()
    return None if not text or text == ALL_SITES_ID else text


def sites_for(kind: str, site_id: str | None, entity_ref: dict | None) -> tuple[str, ...]:
    """The sites a watch of this kind, site and reference is about: its own site, a route's
    warehouses, else none.

    >>> sites_for("product", "BRI", {}), sites_for("route", None, {"warehouses": ["BRI", "LON"]})
    (('BRI',), ('BRI', 'LON'))
    >>> sites_for("product", None, {}), sites_for("measure", None, {"site_id": "all"})
    ((), ())
    """
    if site_id:
        return (site_id,)
    if kind == "route":
        return tuple(str(w) for w in (entity_ref or {}).get("warehouses") or () if w)
    return ()


def sites_of(watch: WatchLike) -> tuple[str, ...]:
    """The sites a stored watch is about (sites_for on its own fields)."""
    return sites_for(watch.kind, watch.site_id, watch.entity_ref)


def needs_site(watch: WatchLike) -> bool:
    """Whether the watch is an old product, location or zone stored without a site.

    (product with no site) -> True ; (product at BRI, route over two sites, fill rate of all) -> False
    """
    return watch.kind in VIEW_SITE_KINDS and not watch.site_id


def is_all_sites(watch: WatchLike) -> bool:
    """Whether the watch is the whole customer's fill rate.

    (measure fill_rate:all) -> True ; (measure fill_rate:BRI, route) -> False
    """
    return watch.kind == "measure" and (watch.entity_ref or {}).get("site_id") == ALL_SITES_ID


def in_view(watch: WatchLike, view_site: str | None) -> bool:
    """Whether a view lists the watch: All sites lists every one; a site lists its own and the
    old no-site ones.

    (product at LON, "BRI") -> False ; (route over BRI and LON, "BRI") -> True ; (old product, "BRI") -> True ;
    (fill rate of all, "BRI") -> False ; (anything, None) -> True
    """
    if view_site is None:
        return True
    return needs_site(watch) or view_site in sites_of(watch)


def used_at(watches: Iterable[WatchLike], site_id: str) -> int:
    """How many of a site's ten places the watches take; an old no-site watch takes one everywhere.

    ([product at BRI, product at LON, old product], "BRI") -> 2
    """
    return sum(1 for w in watches if in_view(w, site_id))


def may_still_see(record, watch: WatchLike) -> bool:
    """Whether the owner's access still covers everything the watch is about: every warehouse of
    a route, the site of a site's watch, every site for the whole customer's fill rate.

    (route over BRI and LON, record BRI only) -> False ; (fill rate of all, record without all_sites) -> False ;
    (old product, any active record) -> True
    """
    if is_all_sites(watch) and not record.all_sites:
        return False
    return all(record.may_see(site) for site in sites_of(watch))
