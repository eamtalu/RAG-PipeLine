"""The one label a scoped message carries: which company and which sites it is about.

"Company 915 · Brighton" under a routine's result, on a bell notification, on a channel post and
on a watch's change. Built from the event's own saved scope, never from what the dashboard has
selected, so a result made for Brighton reads "Brighton" whoever opens it and wherever. A message
that is about no company (an access request, a welcome) gets no label at all. Used by the
routines' rows and runs, the watchlist, the bell and the channel posts.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from sqlalchemy.ext.asyncio import AsyncSession

from app.persistence.repositories.site_repository import SiteRepository

#: How many sites a label names before it counts the rest.
NAMED_SITES = 3
ALL_SITES = "All sites"


def text(company: str | None, site_ids: Sequence[str] | None, *, names: Mapping[str, str]) -> str | None:
    """The label of something about `company` and `site_ids`; None for something unscoped.
    `names` are the data space's active sites in their usual order, id to name.

    >>> sites = {"BRI": "Brighton", "BIC": "Bicester", "LON": "London", "MAN": "Manchester"}
    >>> text("915", ["BRI"], names=sites)
    'Company 915 · Brighton'
    >>> text("915", ["LON", "BRI"], names=sites)
    'Company 915 · Brighton, London'
    >>> text("915", ["BRI", "BIC", "LON", "MAN"], names={**sites, "LIV": "Liverpool"})
    'Company 915 · Brighton, Bicester, London +1'
    >>> text("915", list(sites), names=sites), text("915", None, names=sites)
    ('Company 915 · All sites', 'Company 915 · All sites')
    >>> text(None, ["BRI"], names=sites) is None
    True
    """
    if not company:
        return None
    # Step 1: "All sites" only when the event truly covers the whole company: it names no site
    # at all, or every site the company has. One site of a one-site company is still named
    if site_ids is None or (len(names) > 1 and set(names) <= set(site_ids)):
        return f"Company {company} · {ALL_SITES}"
    # Step 2: Name the sites in the order people know them, three at most, then count the rest,
    # so a long list stays one line under a notification
    ordered = [s for s in names if s in set(site_ids)] + sorted(s for s in site_ids if s not in names)
    shown = ", ".join(names.get(s, s) for s in ordered[:NAMED_SITES])
    more = len(ordered) - NAMED_SITES
    return f"Company {company} · {shown}" + (f" +{more}" if more > 0 else "") if ordered else f"Company {company}"


async def site_names(db: AsyncSession, customer_code: str) -> dict[str, str]:
    """The data space's active sites, id to name, in switcher order.

    ("acme") -> {"BRI": "Brighton", "BIC": "Bicester"}
    """
    return {s.site_id: s.name for s in await SiteRepository(db).list_active(customer_code)}
