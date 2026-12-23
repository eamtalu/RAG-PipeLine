"""One read-only snapshot with a page's own data scope, for every report builder (chunk 420).

A page holds a session limited to a company (and perhaps a site); a builder must check its approved
rule and read its rows in one snapshot, or an edit between the two could pair the checked rule with
rows rebuilt under another. `snapshot_like` opens that snapshot on the page's database with the
page's scope, so the page keeps its own session and the builder never reads outside its scope.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import AsyncIterator

from sqlalchemy.ext.asyncio import AsyncSession

from app.persistence.repositories.site_repository import SiteRepository
from app.services import access, scoped_data


@asynccontextmanager
async def snapshot_like(db) -> AsyncIterator:
    """A short read-only REPEATABLE READ session on the caller's database, with the caller's
    data scope, so the definition check and the read see one snapshot while the page keeps its
    own session (review of chunk 420: a rule edited and rows rebuilt between them never mix).

    (a session limited to company 701) -> a snapshot session limited to 701 as well
    """
    snapshot = AsyncSession(bind=db.bind, expire_on_commit=False)
    try:
        scope = scoped_data.scope_in(db)
        if scope is not None:
            scoped_data.limit_session(snapshot, scope)
        await snapshot.connection(execution_options={"isolation_level": "REPEATABLE READ",
                                                     "postgresql_readonly": True})
        yield snapshot
    finally:
        await snapshot.close()


async def site_places(db: AsyncSession, customer_code: str,
                      site_id: str | None) -> tuple[tuple[str | None, str | None], ...]:
    """The (company, warehouse) pairs a site reads, as the governed path resolves them, within
    the session's company; every place for no site (review of chunk 422: a site's id is not
    always its warehouse code).

    (BRI = 701/BRX) -> (("701", "BRX"),) ; (None) -> ((None, None),) ; (an unknown or retired
    site, several companies and none chosen, or every company disabled) -> () ; (no company ever
    recorded, a system caller) -> the site's pairs, read by customer as before (chunk 279)

    Call it before `snapshot_like`, never inside one: it borrows its own short connection, so a
    page never holds two while it waits for a third (review of chunk 422).
    """
    if site_id is None:
        return ((None, None),)
    # Step 1: Read the tenant's own site and company settings on a plain short session of the
    # same database, because they are configuration, which a data scope does not classify
    async with AsyncSession(bind=db.bind, expire_on_commit=False) as config:
        active = {site.site_id for site in await SiteRepository(config).list_active(customer_code)}
        _enabled, recorded = await access.company_census(config, customer_code)
        scope = await scoped_data.sites_scope(config, customer_code, all_sites=False,
                                              site_ids=(site_id,),
                                              company=scoped_data.company_of(db))
    # Step 2: A site the tenant does not have, or a choice between companies nobody made, reads
    # nothing, otherwise its id would be taken for a warehouse code ("BRX") or both companies
    # read; only a data space that never recorded a company reads by customer, as a system
    # caller always has, never one whose companies were all disabled (review 4 of chunk 422)
    is_legacy_space = scope.closed_reason == scoped_data.NO_COMPANY and not recorded
    if site_id not in active or (scope.is_closed and not is_legacy_space):
        return ()
    return tuple((place.company, place.warehouse) for place in scope.site_places)

