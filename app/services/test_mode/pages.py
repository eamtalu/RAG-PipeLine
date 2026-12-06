"""The test company's pages, built while someone looks at them (step 90).

For every test space and company someone is in Test on: the site list, Overview, Health check, Pick
releases and the all-sites view, read inside that company of the test space and written under the
test space's own company keys, never under a key a live row uses and never under the key without a
company (two test companies would overwrite each other there). Issues, Forecast, Watching and the
routine library have no test pages in this version (owner, 5 Dec 2026). Run by the consumer.

Chunk 307 (a switch took about 30 s live, 6 Dec 2026): a switch builds only the site list and the
page the person lands on, answers, and builds the rest right after (`build_landing`, `start_rest`).
One build at a time per company: the minute sweep leaves a company alone while a switch is building
it and for 5 minutes after any build, because test data changes only when test logs arrive and two
builds of the same pages at once slowed each other (the first cause of the 30 s).
"""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timezone

from app.services.checks import site_checks
from app.services.teams import all_sites, home_snapshot, releases_detail
from app.services.teams.mirror import ChangeTracker, MirrorWriter, envelope, write_company_row, write_if_changed
from app.services.teams.sites import ALL_SITES_ID, company_reader, list_sites
from app.services.test_mode.store import TestView, active_views

logger = logging.getLogger(__name__)

#: How long a company's pages count as fresh after a build; the sweep rebuilds them after that.
REBUILD_SECONDS = 300.0
_clock = time.monotonic
#: (space, company) whose pages a switch is building now, and when each was last built. One
#: consumer process runs the switches and the sweep, so memory is the right place for both.
_building: set[tuple[str, str]] = set()
_built_at: dict[tuple[str, str], float] = {}
_tasks: set[asyncio.Task] = set()


def _key(view: TestView) -> tuple[str, str]:
    return view.space, view.company


def is_fresh(view: TestView) -> bool:
    """Whether a company's pages are being built now or were built in the last 5 minutes.

    >>> forget_builds(); v = TestView("acme-test", "940"); is_fresh(v)
    False
    >>> _built_at[("acme-test", "940")] = _clock(); is_fresh(v)
    True
    """
    key = _key(view)
    return key in _building or _clock() - _built_at.get(key, float("-inf")) < REBUILD_SECONDS


def forget_builds() -> None:
    """Forget every build, as after a restart (tests, and a build that must be redone)."""
    _building.clear()
    _built_at.clear()


async def wait_for_builds() -> None:
    """Wait for the rest-of-the-page builds started by switches (tests; a clean shutdown)."""
    while _tasks:
        await asyncio.gather(*list(_tasks), return_exceptions=True)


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
            # chunk 307: never a second build of the same pages beside a switch's, nor a rebuild of
            # pages built in the last 5 minutes
            if is_fresh(view):
                continue
            try:
                await _build(db, view, mirror, tracker, factory, max_sites=max_sites, target=target,
                             share_limit=share_limit)
                _built_at[_key(view)] = _clock()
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


async def build_landing(view: TestView, mirror: MirrorWriter, *, site_id: str | None, max_sites: int = 3,
                        target: float = 0.98, share_limit: float = 0.20, session_factory=None) -> str:
    """The pages a person sees first after a switch: their site's Health check and Overview and the site
    list; the site built ("all" when the test company has no site of that id). Marks the company as being
    built until `start_rest` finishes, so the sweep leaves it alone.

    (acme-test 940, from BRI, a site of 940) -> "BRI" with CO#940#SITE#BRI#CHECKS, #HOME and the site list ;
    (from ZZZ, or All sites) -> "all"
    """
    from app.config.database import async_session

    factory = session_factory or async_session
    _building.add(_key(view))
    try:
        return await _landing(view, mirror, factory, site_id=site_id, max_sites=max_sites, target=target,
                              share_limit=share_limit)
    except Exception:
        # a landing build that failed starts no rest, so nothing would clear the mark: clear it here
        # and the next sweep builds the company
        _building.discard(_key(view))
        raise


async def _landing(view: TestView, mirror: MirrorWriter, factory, *, site_id: str | None, max_sites: int,
                   target: float, share_limit: float) -> str:
    async with factory() as db:
        sites = (await list_sites(db, view.space))[:max_sites]
        site = next((s for s in sites if s.site_id == site_id), None)
        stamp = datetime.now(timezone.utc).timestamp()
        # Step 1: The landing page first, so the switch can answer as soon as it is there
        async with company_reader(db, view.space, site=site, session_factory=factory, company=view.company) as reader:
            await _write(mirror, None, view, "site_checks", await site_checks.compute(
                reader, view.space, site, target=target, share_limit=share_limit), site, stamp)
            home = await home_snapshot.compute(reader, view.space, site)
            if home is not None:
                await _write(mirror, None, view, "site_home", home, site, stamp)
        # Step 2: The site list, so the page offers the test company's sites at once
        await _write_listing(mirror, None, view, sites, stamp)
    return site.site_id if site else ALL_SITES_ID


def start_rest(view: TestView, mirror: MirrorWriter, *, landed_on: str, max_sites: int = 3, target: float = 0.98,
               share_limit: float = 0.20, session_factory=None) -> asyncio.Task:
    """Build the rest of a switched-to company's pages in the background; the answer does not wait for it."""
    task = asyncio.create_task(_rest(view, mirror, landed_on=landed_on, max_sites=max_sites, target=target,
                                     share_limit=share_limit, session_factory=session_factory))
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)
    return task


async def _rest(view: TestView, mirror: MirrorWriter, *, landed_on: str, max_sites: int, target: float,
                share_limit: float, session_factory) -> None:
    """Every page the landing build skipped; a failure is logged and leaves the company for the sweep."""
    from app.config.database import async_session

    factory = session_factory or async_session
    is_built = False
    try:
        async with factory() as db:
            await _build(db, view, mirror, None, factory, max_sites=max_sites, target=target, share_limit=share_limit,
                         skip={(landed_on, "site_checks"), (landed_on, "site_home")})
        is_built = True
    except Exception:
        logger.exception("test_mode.rest_failed space=%s company=%s", view.space, view.company)
    finally:
        # Step 2: Fresh only when it worked, otherwise the next sweep builds the company again
        _building.discard(_key(view))
        if is_built:
            _built_at[_key(view)] = _clock()


async def _write(mirror: MirrorWriter, tracker: ChangeTracker | None, view: TestView, row_type: str, row: dict,
                 site, stamp: float) -> None:
    await write_company_row(mirror, tracker, row_type, view.space, site_id=site.site_id if site else ALL_SITES_ID,
                            company=view.company, payload=row, as_of=row["as_of"], now=stamp, with_plain=False)


async def _write_listing(mirror: MirrorWriter, tracker: ChangeTracker | None, view: TestView, sites, stamp: float) -> None:
    listing = {"customer_code": view.space, "customer_name": view.space,
               "default_site_id": sites[0].site_id if sites else ALL_SITES_ID,
               "sites": [{"site_id": s.site_id, "name": s.name} for s in sites]}
    await write_if_changed(mirror, tracker, envelope("sites", view.space, payload=listing,
                                                     as_of=datetime.now(timezone.utc).isoformat(), now=stamp),
                           now=stamp)


async def _build(db, view: TestView, mirror: MirrorWriter, tracker: ChangeTracker | None, factory, *,
                 max_sites: int, target: float, share_limit: float, skip: frozenset | set = frozenset()) -> None:
    """One test company's pages: each site and the whole company, then the site list last; `skip` names
    (site id, row type) pairs already built (the landing pages of a switch)."""
    sites = (await list_sites(db, view.space))[:max_sites]
    stamp = datetime.now(timezone.utc).timestamp()

    async def write(row_type: str, row: dict, site_id: str) -> None:
        await write_company_row(mirror, tracker, row_type, view.space, site_id=site_id, company=view.company,
                                payload=row, as_of=row["as_of"], now=stamp, with_plain=False)

    # Step 1: Every page is read inside the test company, the whole company and each site in its own scope
    for site in [None, *sites]:
        site_id = site.site_id if site else ALL_SITES_ID
        async with company_reader(db, view.space, site=site, session_factory=factory, company=view.company) as reader:
            if (site_id, "site_home") not in skip:
                home = await home_snapshot.compute(reader, view.space, site)
                if home is not None:
                    await write("site_home", home, site_id)
            if (site_id, "site_checks") not in skip:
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
