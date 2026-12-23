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

from app.services import scoped_data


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

    (BRI = 701/BRX) -> (("701", "BRX"),) ; (None) -> ((None, None),) ; (an unknown site) -> ()
    """
    if site_id is None:
        return ((None, None),)
    # the tenant's own site and company settings are read on a plain session of the same
    # database: they are configuration, which a data scope does not classify
    async with AsyncSession(bind=db.bind, expire_on_commit=False) as config:
        scope = await scoped_data.sites_scope(config, customer_code, all_sites=False,
                                              site_ids=(site_id,),
                                              company=scoped_data.company_of(db))
    return tuple((place.company, place.warehouse) for place in scope.site_places)

