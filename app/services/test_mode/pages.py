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

Chunk 308 (940 -> 920 -> Live still took up to 15 s): the rest is started only once the answer is
posted, two switches to one company share one build, and a build nobody looks at any more is stopped
when its last viewer switches away (`cancel_build`). A stopped or failed build is never marked built,
so the next switch or sweep builds that company again in full.
"""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timezone

from app.services.checks import site_checks
from app.services.teams import (all_sites, deliveries_page, floor_nights, floor_page, home_snapshot, releases_detail,
                                scanners_page, stock_extra, stock_page)
from app.services.teams.mirror import ChangeTracker, MirrorWriter, envelope, write_company_row, write_if_changed
from app.services.teams.sites import ALL_SITES_ID, company_reader, list_sites
from app.services.test_mode.store import TestView, active_views, is_watched
from app.settings import settings

logger = logging.getLogger(__name__)

#: How long a company's pages count as fresh after a build; the sweep rebuilds them after that.
REBUILD_SECONDS = 300.0
#: How long a switch's landing build keeps the sweep away while its answer is posted and its rest
#: starts; a switch that never starts its rest (a crash in between) stops blocking after this.
CLAIM_SECONDS = 60.0
#: What a landing build returns when the person has no site to land on (chunk 314): no landing page
#: was built, so the rest builds every page; it is never a site id.
NO_LANDING = "-"
_clock = time.monotonic
#: When a switch last built a company's landing pages, each company's running rest-of-the-pages build,
#: and when each was last built in full. One consumer process runs the switches and the sweep, so
#: memory is the right place for all three.
_claimed_at: dict[tuple[str, str], float] = {}
_rest_tasks: dict[tuple[str, str], asyncio.Task] = {}
_built_at: dict[tuple[str, str], float] = {}


def _key(view: TestView) -> tuple[str, str]:
    return view.space, view.company


def _is_running(key: tuple[str, str]) -> bool:
    task = _rest_tasks.get(key)
    return task is not None and not task.done() and not task.cancelling()


def is_fresh(view: TestView) -> bool:
    """Whether a company's pages are being built now or were built in the last 5 minutes.

    >>> forget_builds(); v = TestView("acme-test", "940"); is_fresh(v)
    False
    >>> _built_at[("acme-test", "940")] = _clock(); is_fresh(v)
    True
    """
    key, now = _key(view), _clock()
    return (_is_running(key) or now - _claimed_at.get(key, float("-inf")) < CLAIM_SECONDS
            or now - _built_at.get(key, float("-inf")) < REBUILD_SECONDS)


def running_builds() -> set[tuple[str, str]]:
    """The (space, company) whose rest-of-the-pages build is under way and not being stopped.

    >>> forget_builds(); running_builds()
    set()
    """
    return {key for key in _rest_tasks if _is_running(key)}


def forget_builds() -> None:
    """Forget every build, as after a restart (tests, and a build that must be redone)."""
    _claimed_at.clear()
    _built_at.clear()


async def wait_for_builds() -> None:
    """Wait for the rest-of-the-page builds started by switches (tests; a clean shutdown)."""
    while _rest_tasks:
        await asyncio.gather(*list(_rest_tasks.values()), return_exceptions=True)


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
        await _build_extras(db, view, mirror, factory, max_sites=max_sites)


async def build_landing(view: TestView, mirror: MirrorWriter, *, site_id: str | None,
                        allowed: tuple[str, ...] | None = None, max_sites: int = 3, target: float = 0.98,
                        share_limit: float = 0.20, session_factory=None) -> str:
    """The pages a person sees first after a switch: their site's Health check and Overview and the site
    list; the site built ("all" when the test company has no site of that id). `allowed` names the only
    sites the person may land on (None: every site and All sites), so a Supervisor never lands on All
    sites (chunk 314). Claims the company until `start_rest` takes over (at most CLAIM_SECONDS), so the
    sweep leaves it alone meanwhile.

    (acme-test 940, from BRI, a site of 940) -> "BRI" with CO#940#SITE#BRI#CHECKS, #HOME and the site list ;
    (from ZZZ, or All sites) -> "all" ; (allowed ("LON",), from ZZZ) -> "LON" ;
    (allowed ()) -> NO_LANDING with the site list only
    """
    from app.config.database import async_session

    factory = session_factory or async_session
    _claimed_at[_key(view)] = _clock()
    try:
        return await _landing(view, mirror, factory, site_id=site_id, allowed=allowed, max_sites=max_sites,
                              target=target, share_limit=share_limit)
    except Exception:
        # a landing build that failed starts no rest, so nothing would clear the claim: clear it here
        # and the next sweep builds the company
        _claimed_at.pop(_key(view), None)
        raise


async def _landing(view: TestView, mirror: MirrorWriter, factory, *, site_id: str | None,
                   allowed: tuple[str, ...] | None, max_sites: int, target: float, share_limit: float) -> str:
    async with factory() as db:
        sites = (await list_sites(db, view.space))[:max_sites]
        site = _landing_site(sites, site_id, allowed)
        stamp = datetime.now(timezone.utc).timestamp()
        # Step 1: A person with no site to land on gets the site list only, because the edge cuts it
        # down to none of theirs and the page shows its empty state, never All sites instead
        if allowed is not None and site is None:
            await _write_listing(mirror, None, view, sites, stamp)
            return NO_LANDING
        # Step 2: The landing page first, so the switch can answer as soon as it is there
        async with company_reader(db, view.space, site=site, session_factory=factory, company=view.company) as reader:
            await _write(mirror, None, view, "site_checks", await site_checks.compute(
                reader, view.space, site, target=target, share_limit=share_limit), site, stamp)
            home = await home_snapshot.compute(reader, view.space, site)
            if home is not None:
                await _write(mirror, None, view, "site_home", home, site, stamp)
        # Step 3: The site list, so the page offers the test company's sites at once
        await _write_listing(mirror, None, view, sites, stamp)
    return site.site_id if site else ALL_SITES_ID


def _landing_site(sites: list, site_id: str | None, allowed: tuple[str, ...] | None):
    """The site a switch lands on: the one switched from when it may, else the first allowed; None is
    All sites for a person of every site, and no site at all for anyone else.

    ([BRI, LON], "LON", None) -> LON ; ([BRI, LON], "ZZZ", None) -> None ;
    ([BRI, LON], "BRI", ("LON",)) -> LON ; ([BRI], "BRI", ()) -> None
    """
    if allowed is None:
        return next((s for s in sites if s.site_id == site_id), None)
    mine = [s for s in sites if s.site_id in allowed]
    return next((s for s in mine if s.site_id == site_id), mine[0] if mine else None)


async def start_rest_if_watched(view: TestView, mirror: MirrorWriter, *, landed_on: str, max_sites: int = 3,
                                target: float = 0.98, share_limit: float = 0.20,
                                session_factory=None) -> asyncio.Task | None:
    """Start the rest of a company's pages once the switch's answer is posted, unless nobody is on it now.

    (u-adm still on 940) -> the build's task ; (u-adm already switched on to 920) -> None, claim dropped
    """
    from app.config.database import async_session

    async with (session_factory or async_session)() as db:
        is_wanted = await is_watched(db, view)
    if not is_wanted:
        # Step 1: A second switch overtook this one: build nothing for a company nobody looks at
        _claimed_at.pop(_key(view), None)
        return None
    return start_rest(view, mirror, landed_on=landed_on, max_sites=max_sites, target=target,
                      share_limit=share_limit, session_factory=session_factory)


def start_rest(view: TestView, mirror: MirrorWriter, *, landed_on: str, max_sites: int = 3, target: float = 0.98,
               share_limit: float = 0.20, session_factory=None) -> asyncio.Task | None:
    """Build the rest of a switched-to company's pages in the background; None when one is already under way.

    (940, nothing building) -> a new task ; (940, another Admin's switch already building it) -> None
    """
    key = _key(view)
    _claimed_at.pop(key, None)
    if _is_running(key):
        return None
    task = asyncio.create_task(_rest(view, mirror, landed_on=landed_on, max_sites=max_sites, target=target,
                                     share_limit=share_limit, session_factory=session_factory))
    _rest_tasks[key] = task
    return task


def cancel_build(view: TestView) -> bool:
    """Stop a company's rest-of-the-pages build, for when its last viewer switched away; whether one ran.

    (940 building, its one viewer moved to 920) -> True, nothing of 940 marked built ; (nothing building) -> False
    """
    key = _key(view)
    if not _is_running(key):
        return False
    _rest_tasks[key].cancel()
    return True


async def _rest(view: TestView, mirror: MirrorWriter, *, landed_on: str, max_sites: int, target: float,
                share_limit: float, session_factory) -> None:
    """Every page the landing build skipped; a failure is logged and leaves the company for the sweep."""
    from app.config.database import async_session

    factory, key, started, outcome = session_factory or async_session, _key(view), _clock(), "failed"
    try:
        async with factory() as db:
            await _build(db, view, mirror, None, factory, max_sites=max_sites, target=target, share_limit=share_limit,
                         skip={(landed_on, "site_checks"), (landed_on, "site_home")})
        # Step 1: Fresh only when every page was written, so a stopped or failed build is built again
        _built_at[key] = _clock()
        outcome = "built"
        # Step 2: The Stock drill-downs last and after the company is marked built (chunk 353): they
        # are optional, so the person who switched sees them at once when they work, and nothing
        # waits for them when they do not
        async with factory() as db:
            await _build_extras(db, view, mirror, factory, max_sites=max_sites)
    except asyncio.CancelledError:
        # stopped during the drill-downs, the pages are all there: it stays "built"
        outcome = "stopped" if outcome == "failed" else outcome
        raise
    except Exception:
        logger.exception("test_mode.rest_failed space=%s company=%s", view.space, view.company)
    finally:
        # Step 3: Let go of the company, unless a newer build of it has already taken the slot
        if _rest_tasks.get(key) is asyncio.current_task():
            del _rest_tasks[key]
        logger.info("test_mode.rest_done space=%s company=%s outcome=%s ms=%d", view.space, view.company,
                    outcome, (_clock() - started) * 1000)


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

    # Step 1: Every page is read inside the test company, the whole company and each site in its own scope;
    # a pause between pages so the consumer's other jobs (a switch, a Notify me) get a turn
    for site in [None, *sites]:
        await asyncio.sleep(0)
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
            await write("site_stock", await stock_page.compute(reader, view.space, site), site_id)
            # chunk 357: the Deliveries page and its customers, read inside the test company like the rest
            await write("site_deliveries", await deliveries_page.compute(reader, view.space, site), site_id)
            await write("site_delivery_customers", {
                **await deliveries_page.compute_customers(reader, view.space, site),
                "fresh_for_seconds": int((tracker.max_age_seconds if tracker else 0) + deliveries_page.FRESH_GRACE_SECONDS),
            }, site_id)
            # chunk 371: the Scanners page; the telemetry carries no company, so it is read by data space and
            # site on the plain session and is the same for every company of the test space
            await write("site_scanners", await scanners_page.compute(db, view.space, site), site_id)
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


async def _build_extras(db, view: TestView, mirror: MirrorWriter, factory, *, max_sites: int) -> None:
    """One test company's Stock drill-downs, for the whole company and each site. Optional, so
    never part of `_build`: a drill-down that fails or stalls leaves the row that says so
    (stock_extra.write_row never raises) and holds back no page and not the site list.

    (acme-test 940, sites BIC and LON) -> CO#940#SITE#all|BIC|LON#STOCKEXTRA
    """
    for site in [None, *(await list_sites(db, view.space))[:max_sites]]:
        await asyncio.sleep(0)
        async with company_reader(db, view.space, site=site, session_factory=factory, company=view.company) as reader:
            await stock_extra.write_row(mirror, reader, view.space, site, company=view.company, with_plain=False)


async def sweep_extras(mirror: MirrorWriter, *, max_sites: int = 3, session_factory=None) -> list[tuple[str, str]]:
    """Build the Stock drill-downs of every test company someone is in Test on; the (space, company)
    done. Run by the drill-downs' own loop (chunk 353), never by the minute sweep, so a slow
    drill-down of one test company delays no page of another, nor Overview's minute.

    (nobody in Test) -> [] ; (one Admin on acme-test 940) -> [("acme-test", "940")]
    """
    from app.config.database import async_session

    factory = session_factory or async_session
    done: list[tuple[str, str]] = []
    async with factory() as db:
        for view in sorted({view for _live, view in await active_views(db)}, key=lambda v: (v.space, v.company)):
            try:
                await _build_extras(db, view, mirror, factory, max_sites=max_sites)
                done.append((view.space, view.company))
            except Exception:
                logger.exception("test_mode.extras_failed space=%s company=%s", view.space, view.company)
                await db.rollback()
    return done


async def sweep_floors(mirror: MirrorWriter, *, floors: dict[str, set[str]], tracker: ChangeTracker | None = None,
                       session_factory=None) -> list[tuple[str, str, str]]:
    """Write the Floor page (chunk 426) of every test company someone is in Test on, for the sites
    whose floor is drawn; the (space, company, site) written. Run by the floor's own loop, because
    its first pass reads weeks of logs, which must hold back no other page of Test, nor Overview.

    (nobody in Test) -> [] ; (acme-test 940, "acme-test:AAA" drawn) -> [("acme-test", "940", "AAA")]
    """
    from app.config.database import async_session

    factory = session_factory or async_session
    async with factory() as db:
        views = sorted({view for _live, view in await active_views(db)}, key=lambda v: (v.space, v.company))
        wanted = [(view, site) for view in views if view.space in floors
                  for site in await list_sites(db, view.space) if site.site_id in floors[view.space]]
        done: list[tuple[str, str, str]] = []
        for view, site in wanted:
            try:
                async with company_reader(db, view.space, site=site, session_factory=factory, company=view.company) as reader:
                    built = await floor_page.compute(reader, view.space, site)
                await floor_page.write_rows(mirror, tracker, view.space, site, view.company, built)
                done.append((view.space, view.company, site.site_id))
            except Exception:
                logger.exception("test_mode.floor_failed space=%s company=%s site=%s", view.space, view.company, site.site_id)
                await db.rollback()
    return done


async def sweep_floor_nights(mirror: MirrorWriter, *, floors: dict[str, set[str]], tracker: ChangeTracker | None = None,
                             session_factory=None) -> list[tuple[str, str, str]]:
    """Keep the nights before last night (chunk 430) of every test company someone is in Test on,
    for the sites whose floor is drawn; the (space, company, site) looked at. Run by the loop of
    those nights, so the Floor of Test opens as many nights as the Floor of Live does.

    (nobody in Test) -> [] ; (acme-test 940, "acme-test:AAA" drawn) -> [("acme-test", "940", "AAA")]
    """
    from app.config.database import async_session

    if settings.teams_floor_earlier_nights <= 1:
        return []
    factory = session_factory or async_session
    async with factory() as db:
        views = sorted({view for _live, view in await active_views(db)}, key=lambda v: (v.space, v.company))
        wanted = [(view, site) for view in views if view.space in floors
                  for site in await list_sites(db, view.space) if site.site_id in floors[view.space]]
        done: list[tuple[str, str, str]] = []
        for view, site in wanted:
            try:
                async with company_reader(db, view.space, site=site, session_factory=factory, company=view.company) as reader:
                    built = await floor_nights.keep(reader, view.space, site)
                await floor_nights.write_rows(mirror, tracker, view.space, site, view.company, built)
                done.append((view.space, view.company, site.site_id))
            except Exception:
                logger.exception("test_mode.floor_nights_failed space=%s company=%s site=%s", view.space, view.company, site.site_id)
                await db.rollback()
    return done
