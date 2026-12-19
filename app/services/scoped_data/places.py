"""Scopes with the company and warehouse pairs of their sites: a person's (`scope_for`), a set
of sites' with no person behind it (`sites_scope`), one cut down to another (`narrow`), and
whether one row is inside a scope (`can_read`)."""

from __future__ import annotations

from dataclasses import replace

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.persistence.repositories.site_repository import SiteRepository
from app.services import access
from app.services.scoped_data import registry
from app.services.scoped_data.scope import DataScope, Place
from app.services.scoped_data.session import company_of, is_limited


async def scope_for(db: AsyncSession, record: access.AccessRecord | None, *,
                    customer_code: str) -> DataScope:
    """The scope a record gives, each site resolved to the pairs it stands for.

    (supervisor of BRI, BRI = 911/BRI and 920/BRI) -> DataScope(places=(911/BRI, 920/BRI)) ;
    (a site with no pairs) -> that site as its own warehouse ; (no record) -> nothing ;
    (a space with no enabled company) -> a closed scope, which reads nothing and says why
    """
    scope = DataScope.from_record(record, customer_code=customer_code)
    if record is None:
        return scope
    return await _with_places(db, await _within_company(db, scope))


async def sites_scope(db: AsyncSession, customer_code: str, *, all_sites: bool,
                      site_ids: tuple[str, ...] | list[str], company: str | None = None) -> DataScope:
    """The scope of a set of sites with no person behind it, as a notification group has; `company`
    names which enabled company to read, for a test space that has several (step 90).

    ("acme", all_sites=True) -> every site ; ("acme", site_ids=["BRI"]) with BRI = 915/BRI ->
    DataScope(sites=("BRI",), places=(915/BRI,)) ; (no site) -> a scope that reads nothing ;
    ("acme-test", company="940") -> 940's rows only, when 940 is enabled there
    """
    scope = (DataScope.for_system(customer_code) if all_sites
             else DataScope(customer_code=customer_code, site_ids=tuple(sorted(set(site_ids)))))
    if company:
        scope = replace(scope, company=company)
    return await _with_places(db, await _within_company(db, scope))


async def narrow(db: AsyncSession, scope: DataScope, *, all_sites: bool,
                 site_ids: tuple[str, ...] | list[str]) -> DataScope:
    """A scope cut down to the sites it shares with a set of sites; never wider than either.

    (all sites, group BRI) -> BRI with its places ; (BRI, an all-sites group) -> BRI unchanged ;
    (BRI, group LON) -> no site, so nothing is read
    """
    # Step 1: A set that is every site takes nothing away
    if all_sites:
        return scope
    # Step 2: Keep the sites both have, then resolve their places again, because the pairs of
    # a dropped site must not stay readable
    wanted = sorted(set(site_ids))
    kept = wanted if scope.all_sites else [site for site in wanted if site in scope.site_ids]
    return await _with_places(db, replace(scope, all_sites=False, site_ids=tuple(kept), places=()))


async def can_read(db: AsyncSession, scope: DataScope, model, row_id) -> bool:
    """Whether one row of a classified table is inside a scope, by the table's own rule.

    (a BRI scope, Advisory, a London advisory's id) -> False ; (the same, a Brighton one) -> True

    For deciding where something is sent: the rule is the one that limits what a person reads,
    so a channel is never sent what its site's people could not open.
    """
    rule = registry.BY_TABLE[model.__tablename__]
    found = await db.scalar(select(model.id).where(model.id == row_id, rule.condition(scope)))
    return found is not None


#: What a person is told when their data space has no one company to read by.
NO_COMPANY = ("no company is enabled for this data yet; an Admin enables it under Admin, "
              "Companies")
SEVERAL_COMPANIES = "more than one company is enabled for this data and none has been chosen"
NOT_ENABLED = "the company chosen is not enabled for this data; an Admin enables it under Admin, Companies"
NOT_A_SITE = "the site chosen is not a site of this data"


async def _within_company(db: AsyncSession, scope: DataScope) -> DataScope:
    """The scope inside the one enabled company of its data space, or closed when there is not
    exactly one, because a scope is never widened to make a read work (chunk 279). A scope that
    already names a company (a test space's, step 90) keeps it only while it is enabled there.

    (701 enabled) -> company 701 ; (none enabled, or two) -> closed, with the reason ;
    (names 940, 920 and 940 enabled) -> 940 ; (names 960, not enabled) -> closed
    """
    enabled, _recorded = await access.company_census(db, scope.customer_code)
    if scope.company:
        if scope.company in enabled:
            return scope
        return replace(scope, company=None, closed_reason=NOT_ENABLED)
    if len(enabled) != 1:
        return replace(scope, closed_reason=SEVERAL_COMPANIES if enabled else NO_COMPANY)
    return replace(scope, company=enabled[0])


async def _with_places(db: AsyncSession, scope: DataScope) -> DataScope:
    """The scope with each of its sites resolved to the pairs it stands for."""
    # an all-sites scope reads by customer alone and an empty one reads nothing, so neither
    # needs pairs
    if scope.all_sites or not scope.site_ids:
        return scope
    listed = await SiteRepository(db).places_of(scope.customer_code, list(scope.site_ids))
    if not listed:
        return scope
    places = tuple(
        place
        for site in scope.site_ids
        for place in ([Place(company, warehouse) for company, warehouse in listed[site]]
                      if site in listed else [Place(None, site)]))
    return replace(scope, places=places)


async def company_for(db: AsyncSession, customer_code: str) -> str | None:
    """The company a read or a lookup by key is about: the one the session is limited to, else
    the data space's one enabled company; None when there is not exactly one.

    (a session of 701) -> "701" ; (an open session, 701 the only enabled company) -> "701" ;
    (no company enabled, or two, or a session whose scope is closed) -> None
    """
    # Step 1: A limited session already says which company it reads, or that it reads none;
    # it must not be asked for the company list, which is not a table a data scope may read
    if is_limited(db):
        return company_of(db)
    enabled, _recorded = await access.company_census(db, customer_code)
    return enabled[0] if len(enabled) == 1 else None


async def space_scope(db: AsyncSession, customer_code: str, *, company: str | None = None,
                      site_id: str | None = None) -> DataScope | None:
    """The scope of a caller who names a data space and nobody in it, such as the standalone web
    app, which has no sign-in: the one enabled company, every site, unless the caller chose a
    company or a site. The choice only ever narrows: a company must be enabled for the space
    and a site must be one of its active sites, otherwise nothing is read.

    (701 the one enabled company) -> company 701, every site ; (no company recorded for the
    space, nothing chosen) -> None, the caller reads the space as before ; (companies recorded,
    none enabled or two, none chosen) -> a closed scope, because the whole space would add
    companies together ; (701 and 702 enabled, 702 chosen) -> company 702 ; (site BBB chosen)
    -> the pairs BBB stands for ; (site ZZZ, not a site of the space) -> closed
    """
    _enabled, recorded = await access.company_census(db, customer_code)
    if not recorded and not site_id:
        return None
    # Step 1: Start from every site or from the one chosen, because a chosen site is the whole
    # set of sites this caller reads, exactly as a person who selected it in the context bar.
    scope = replace(DataScope.for_system(customer_code), is_unsigned=True)
    if site_id:
        if site_id not in {s.site_id for s in await SiteRepository(db).list_active(customer_code)}:
            return replace(scope, all_sites=False, closed_reason=NOT_A_SITE)
        scope = replace(scope, all_sites=False, site_ids=(site_id,), selected_site=site_id)
    if company:
        scope = replace(scope, company=company)
    # Step 2: A space with no company recorded has no company to read within, so only the
    # site applies; any other space is read inside one enabled company or not at all.
    if recorded:
        scope = await _within_company(db, scope)
    return await _with_places(db, scope)
