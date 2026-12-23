"""A customer's sites for the Teams app (stage D, step 4).

A site is one `warehouse` value on the rows, named in `tenant_sites`. The Home snapshot takes a
`Site` and narrows every settlement read to it; `None` means the whole customer, which the mirror
stores under the id "all". The model never chooses the site: the snapshot writer and, from step 7,
the execution context do.

The page sweeps have no person behind them, so they read through `company_reader` (chunk 286):
a session limited to the data space's one enabled company, every site of it. A page row then
holds that company's figures and no row that names another company or none.
"""

from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import AsyncIterator

from sqlalchemy.ext.asyncio import AsyncSession

from app.persistence.repositories.site_repository import SiteRepository
from app.services import scoped_data

#: The id the whole customer is mirrored under, beside the real sites.
ALL_SITES_ID = "all"


@dataclass(frozen=True)
class Site:
    """One warehouse as the switcher shows it: the value on the rows, and its display name."""

    site_id: str
    name: str


@asynccontextmanager
async def company_reader(db: AsyncSession, customer_code: str, *, site: "Site | None" = None,
                         session_factory=None, company: str | None = None) -> AsyncIterator[AsyncSession]:
    """A short session that reads inside the data space's enabled company, for a sweep that
    builds page rows for nobody in particular: every site of the company, or one site when the
    row is a site's.

    ("acme" with 701 enabled) -> a session whose selects return 701's rows only ;
    (site BRI) -> 701's rows of Brighton only, and no company-wide forecast ;
    ("acme" with no company enabled, or two) -> a session that reads no operational row ;
    ("acme-test", company="940") -> 940's rows of the test space (step 90)
    """
    from app.config.database import async_session

    scope = await scoped_data.sites_scope(db, customer_code, all_sites=site is None,
                                          site_ids=() if site is None else (site.site_id,), company=company)
    async with scoped_data.open_session(session_factory or async_session, scope) as reader:
        yield reader


def with_site(args: dict, site: Site | None) -> dict:
    """The same settlement read, narrowed to one site's rows.

    >>> with_site({"day": "today"}, Site("BRI", "Brighton"))
    {'day': 'today', 'where': ['warehouse==BRI']}
    >>> with_site({"day": "today", "where": ["picked==0"]}, Site("LON", "London"))["where"]
    ['picked==0', 'warehouse==LON']
    >>> with_site({"day": "today"}, None)
    {'day': 'today'}
    """
    if site is None:
        return args
    # FOLLOW-UP (review of chunk 422): this filter takes the site id for its warehouse code,
    # while the report builders resolve the site's own company and warehouse pairs
    # (report_builders/snapshot.site_places). They agree while every site stands for one
    # warehouse of the same code, as on the installations today; before a site may stand for a
    # warehouse of another code (NORTH = LON) or for several, every page filter must read the
    # resolved pairs, or Home could show a fill rate below 100% beside "0 short lines".
    return {**args, "where": [*(args.get("where") or []), f"warehouse=={site.site_id}"]}


async def list_sites(db: AsyncSession, customer_code: str) -> list[Site]:
    """The active sites in switcher order, as plain values.

    (BRI order 1, LON order 2) -> [Site("BRI", "Brighton"), Site("LON", "London")] ; (none) -> []
    """
    return [Site(row.site_id, row.name) for row in await SiteRepository(db).list_active(customer_code)]
