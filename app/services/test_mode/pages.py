"""The test company's pages, built while someone looks at them (step 90).

For every test space and company someone is in Test on: the site list, Overview, Health check, Pick
releases and the all-sites view, read inside that company of the test space and written under the
test space's own company keys, never under a key a live row uses and never under the key without a
company (two test companies would overwrite each other there). Issues, Forecast, Watching and the
routine library have no test pages in this version (owner, 5 Dec 2026). Run by the consumer.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone

from app.services.checks import site_checks
from app.services.teams import all_sites, home_snapshot, releases_detail
from app.services.teams.mirror import ChangeTracker, MirrorWriter, envelope, write_company_row, write_if_changed
from app.services.teams.sites import ALL_SITES_ID, company_reader, list_sites
from app.services.test_mode.store import TestView, active_views

logger = logging.getLogger(__name__)


async def sweep_once(mirror: MirrorWriter, *, tracker: ChangeTracker | None = None, max_sites: int = 3,
                     target: float = 0.98, share_limit: float = 0.20, session_factory=None) -> list[tuple[str, str]]:
    """Build the pages of every test company someone is in Test on; the (space, company) built.

    (nobody in Test) -> [] ; (one Admin on acme-test 940, sites BIC and LON) -> [("acme-test", "940")]
    with CO#940#SITE#all|BIC|LON#HOME, #CHECKS, #RELEASES, CO#940#SITE#all#SITES and SITES
    """
    from app.config.database import async_session

    factory = session_factory or async_session
    built: list[tuple[str, str]] = []
    async with factory() as db:
        views = sorted({view for _live, view in await active_views(db)}, key=lambda v: (v.space, v.company))
        for view in views:
            try:
                await _build(db, view, mirror, tracker, factory, max_sites=max_sites, target=target,
                             share_limit=share_limit)
                built.append((view.space, view.company))
            except Exception:
                logger.exception("test_mode.pages_failed space=%s company=%s", view.space, view.company)
                await db.rollback()
    return built


async def build_view(view: TestView, mirror: MirrorWriter, *, tracker: ChangeTracker | None = None,
                     max_sites: int = 3, target: float = 0.98, share_limit: float = 0.20,
                     session_factory=None) -> None:
    """Build one test company's pages now, as a switch does before it answers.

    (acme-test 940) -> its CO#940#... rows and the site list written
    """
    from app.config.database import async_session

    factory = session_factory or async_session
    async with factory() as db:
        await _build(db, view, mirror, tracker, factory, max_sites=max_sites, target=target,
                     share_limit=share_limit)


async def _build(db, view: TestView, mirror: MirrorWriter, tracker: ChangeTracker | None, factory, *,
                 max_sites: int, target: float, share_limit: float) -> None:
    """One test company's pages: each site and the whole company, then the site list last."""
    sites = (await list_sites(db, view.space))[:max_sites]
    stamp = datetime.now(timezone.utc).timestamp()

    async def write(row_type: str, row: dict, site_id: str) -> None:
        await write_company_row(mirror, tracker, row_type, view.space, site_id=site_id, company=view.company,
                                payload=row, as_of=row["as_of"], now=stamp, with_plain=False)

    # Step 1: Every page is read inside the test company, the whole company and each site in its own scope
    for site in [None, *sites]:
        site_id = site.site_id if site else ALL_SITES_ID
        async with company_reader(db, view.space, site=site, session_factory=factory, company=view.company) as reader:
            home = await home_snapshot.compute(reader, view.space, site)
            if home is not None:
                await write("site_home", home, site_id)
            await write("site_checks", await site_checks.compute(reader, view.space, site, target=target,
                                                                 share_limit=share_limit), site_id)
            await write("site_releases", await releases_detail.compute(reader, view.space, site), site_id)
    if len(sites) >= 2:
        async with company_reader(db, view.space, session_factory=factory, company=view.company) as reader:
            await write("all_sites", await all_sites.compute(reader, view.space, target=target, max_sites=max_sites),
                        "all")
    # Step 2: The list last, so a switcher that reads it finds every site's rows already there
    listing = {"customer_code": view.space, "customer_name": view.space,
               "default_site_id": sites[0].site_id if sites else ALL_SITES_ID,
               "sites": [{"site_id": s.site_id, "name": s.name} for s in sites]}
    await write_if_changed(mirror, tracker, envelope("sites", view.space, payload=listing,
                                                     as_of=datetime.now(timezone.utc).isoformat(), now=stamp),
                           now=stamp)
