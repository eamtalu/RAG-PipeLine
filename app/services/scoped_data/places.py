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
    return await _with_places(db, await _within_company(db, scope, is_person=True))


async def sites_scope(db: AsyncSession, customer_code: str, *, all_sites: bool,
                      site_ids: tuple[str, ...] | list[str]) -> DataScope:
    """The scope of a set of sites with no person behind it, as a notification group has.

    ("acme", all_sites=True) -> every site ; ("acme", site_ids=["BRI"]) with BRI = 915/BRI ->
    DataScope(sites=("BRI",), places=(915/BRI,)) ; (no site) -> a scope that reads nothing
    """
    scope = (DataScope.for_system(customer_code) if all_sites
             else DataScope(customer_code=customer_code, site_ids=tuple(sorted(set(site_ids)))))
    return await _with_places(db, await _within_company(db, scope, is_person=False))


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
    # The sign-in exception is for a person who reads every site, so a cut-down scope loses it
    return await _with_places(db, replace(scope, all_sites=False, site_ids=tuple(kept), places=(),
                                          may_count_unassigned_sign_ins=False))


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


async def _within_company(db: AsyncSession, scope: DataScope, *, is_person: bool) -> DataScope:
    """The scope inside the one enabled company of its data space, or closed when there is not
    exactly one, because a scope is never widened to make a read work (chunk 279).

    (701 enabled, nothing else ever seen, a person with every site) -> company 701, may count
    the sign-ins that name no company ; (701 enabled, 702 seen) -> company 701, may not ;
    (none enabled, or two) -> closed, with the reason
    """
    enabled, recorded = await access.company_census(db, scope.customer_code)
    if len(enabled) != 1:
        return replace(scope, closed_reason=SEVERAL_COMPANIES if enabled else NO_COMPANY)
    # With a second company seen in the space, a sign-in without a company could be that
    # company's, so the count is no longer safe to show.
    is_only_company = recorded == enabled
    return replace(scope, company=enabled[0],
                   may_count_unassigned_sign_ins=is_person and scope.all_sites and is_only_company)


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
