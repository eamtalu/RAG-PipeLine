"""The checks of one site, and the row the Health check page reads (chunk 302).

For a site, or for all sites, the facts are gathered once (the live advisories, today's and the
week's lines, today's deliveries, the stock counts of the last day, the calls of the last day still arriving)
and every check of registry.py is judged from them. The row is mirrored per site and for all
sites under the company's key, beside the other detail pages, by app/teams_consumer.py.
"""

from __future__ import annotations

import logging
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.persistence.models.advisory import AdvisoryAgent
from app.persistence.repositories.customer_repository import get_customer_timezone
from app.services import scoped_data
from app.services.advisories import registry as agents
from app.services.advisories import store as advisories_store
from app.services.advisories.agents import stock
from app.services.analytics import settledness
from app.services.analytics.settle_reads import ReadProblem, UnknownSettlement
from app.services.analytics_at_risk import delivery_store
from app.services.checks import registry
from app.services.teams import exec_home
from app.services.teams.mirror import ChangeTracker, MirrorWriter, write_company_row
from app.services.teams.sites import ALL_SITES_ID, Site, company_reader, list_sites

logger = logging.getLogger(__name__)

ROW_TYPE = "site_checks"
#: How far back a stock count still says something about "now": the stock agent's own window.
COUNT_WINDOW = timedelta(hours=24)
#: The calls "Data is arriving" looks at: the last day's, so a quiet evening still has a day to judge.
CALLS_WINDOW = timedelta(hours=24)


async def calls_arriving(db: AsyncSession, cc: str, site: Site | None, *, now: datetime) -> tuple[int, int]:
    """The handheld calls of the last 24 hours and how many are still arriving (not sealed).

    (BRI, 100 calls of which 1 open) -> (100, 1) ; (a site with no calls) -> (0, 0)
    """
    # The site's own calls, by the shared count (chunk 303); the stored share is per customer
    total, still_open, _ = await settledness.counts(db, cc, since=now - CALLS_WINDOW, until=now,
                                                    warehouse=site.site_id if site else None)
    return total, still_open


async def gather(db: AsyncSession, cc: str, site: Site | None, *, now: datetime, midnight: datetime,
                 target: float, share_limit: float) -> registry.Facts:
    """What one site (or every site) has to be judged on, read once.

    (BRI at 13:00) -> Facts(issues=(its live advisories), lines_today=412, deliveries_today=33, ...)
    """
    # Step 1: The site's own live advisories; another site's must never decide this site's checks
    issues = tuple(
        registry.IssueFact(id=str(a.id), kind=a.kind, severity=a.severity, status=a.status, title=a.title,
                           snoozed_until=a.snoozed_until)
        for a in await advisories_store.live_rows(db, cc) if site is None or a.site_id == site.site_id)
    # Step 2: The figures, each of which may be missing: a data space without the pick settlement
    # has no lines to judge, which is "no data", not a failure of the row
    lines_today = lines_week = 0
    fill_rate = None
    try:
        today = await exec_home.window_metrics(db, cc, site, midnight, now, with_pickers=False)
        week = await exec_home.window_metrics(db, cc, site, midnight - timedelta(days=6), now, with_pickers=False)
        lines_today, lines_week, fill_rate = today["lines"], week["lines"], today["fill_rate"]
    except (UnknownSettlement, ReadProblem):
        logger.debug("checks.no_pick_figures customer=%s site=%s", cc, site.site_id if site else ALL_SITES_ID)
    deliveries = await delivery_store.board_rows(db, cc, dates=[midnight.date()], include_closed=True, limit=5000,
                                                 warehouse=site.site_id if site else None)
    read = await stock.count_read(db, cc, now - COUNT_WINDOW)
    counts = [c for c in read.rows if site is None or c["warehouse"] == site.site_id]
    # Step 3: The calls themselves for "Data is arriving", read within the site like every figure
    calls, still_open = await calls_arriving(db, cc, site, now=now)
    return registry.Facts(
        issues=issues, has_counts=bool(counts), lines_today=lines_today, lines_week=lines_week,
        deliveries_today=len(deliveries), fill_rate=fill_rate, fill_target=target,
        unsealed_share=still_open / calls if calls else None, calls_last_day=calls, share_limit=share_limit,
        incomplete_kinds=frozenset() if read.is_complete else frozenset({"count_gap"}))


async def last_runs(db: AsyncSession, cc: str) -> dict[str, datetime | None]:
    """When each agent last looked: {"stock": 12:45, "delivery": 12:58}."""
    rows = (await db.execute(select(AdvisoryAgent.agent, AdvisoryAgent.last_run_at)
                             .where(AdvisoryAgent.customer_code == cc))).all()
    return {agent: at for agent, at in rows}


async def unfinished_kinds(db: AsyncSession, cc: str) -> frozenset[str]:
    """The issue kinds whose agent's last run did not read everything: {"chronic_short"}."""
    rows = (await db.execute(select(AdvisoryAgent.agent, AdvisoryAgent.last_result)
                             .where(AdvisoryAgent.customer_code == cc))).all()
    return unfinished_from({agent: result for agent, result in rows})


def unfinished_from(results: dict[str, dict | None]) -> frozenset[str]:
    """The issue kinds not finished, from each agent's last result (chunk 341).

    >>> sorted(unfinished_from({"stock": {"error": None, "incomplete": ["chronic_short"]},
    ...                         "delivery": {"error": "ReadProblem"}, "location": None}))
    ['chronic_short', 'delivery_at_risk']
    """
    kinds: set[str] = set()
    for agent, result in results.items():
        result = result or {}
        # Step 1: An agent that failed reconciled nothing, so none of its checks knows anything new
        if result.get("error"):
            kinds |= {c.kind for c in registry.CHECKS if c.agent == agent and c.kind}
        # Step 2: A run that finished names the kinds it could not read whole (chunk 340)
        kinds |= set(result.get("incomplete") or ())
    return frozenset(kinds)


def ran_lately(runs: dict[str, datetime | None], now: datetime) -> frozenset[str]:
    """The agents that looked within their last two cycles (step 90).

    >>> t = datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc)
    >>> sorted(ran_lately({"stock": t - timedelta(minutes=20), "delivery": t - timedelta(hours=2)}, t))
    ['stock']
    """
    return frozenset(agent for agent, at in runs.items()
                     if at is not None and now - at <= timedelta(seconds=2 * agents.spec(agent).cadence_seconds))


def runs_text(check: registry.Check) -> str | None:
    """How often a check is looked at, in words.

    >>> runs_text(registry.BY_ID["leave_complete"]), runs_text(registry.BY_ID["picked_in_full"])
    ('Runs every 5 minutes', 'Runs every 5 minutes')
    >>> runs_text(registry.BY_ID["enough_pickers"]) is None
    True
    """
    if check.off_reason:
        return None
    seconds = agents.spec(check.agent).cadence_seconds if check.agent else 300
    minutes = max(1, round(seconds / 60))
    return f"Runs every {minutes} minutes" if minutes > 1 else "Runs every minute"


async def compute(db: AsyncSession, customer_code: str, site: Site | None, *, now: datetime | None = None,
                  target: float = 0.98, share_limit: float = 0.20) -> dict:
    """The checks of one site, or of all sites, as the Health check page draws them.

    (Site BRI) -> {"site_id": "BRI", "counts": {"failing": 1, ..., "judged": 5, "total": 8}, "checks": [8]} ;
    (a site with nothing today) -> its checks say "no_data", none says "passing"
    """
    # Step 1: The warehouse's clock, so "today" is its day
    tz = ZoneInfo(await get_customer_timezone(db, customer_code))
    now = (now or datetime.now(timezone.utc)).astimezone(tz)
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    # Step 2: The facts once, every check from them, so two checks cannot disagree
    facts = await gather(db, customer_code, site, now=now, midnight=midnight, target=target, share_limit=share_limit)
    runs = await last_runs(db, customer_code)
    facts = replace(facts, agents_ran=ran_lately(runs, now),
                    incomplete_kinds=facts.incomplete_kinds | await unfinished_kinds(db, customer_code))
    checks = []
    for check, judged in zip(registry.CHECKS, registry.judge_all(facts)):
        was_looked_at = judged["status"] in registry.JUDGED
        # a figure is read when the row is built; an agent's finding when the agent last ran
        looked = (runs.get(check.agent) if check.agent else now) if was_looked_at else None
        checks.append({**judged, "last_checked": looked.astimezone(tz).isoformat() if looked else None,
                       "runs": runs_text(check)})
    return {"available": True, "customer_code": customer_code, "site_id": site.site_id if site else ALL_SITES_ID,
            "scope": site.name if site else "all sites", "as_of": now.isoformat(), "timezone": tz.key,
            "counts": registry.counts_of(checks), "checks": checks}


async def sweep_once(mirror: MirrorWriter, *, only: list[str] | None = None, tracker: ChangeTracker | None = None,
                     max_sites: int = 3, target: float = 0.98, share_limit: float = 0.20,
                     session_factory=None) -> list[str]:
    """Mirror the checks of all sites and of each active site, for every bound, enabled customer
    or `only`; the codes written. One failure skips that customer.

    (acme with sites BRI, LON) -> SITE#all#CHECKS, SITE#BRI#CHECKS, SITE#LON#CHECKS ; (mirror down) -> []
    """
    from app.config.database import async_session
    from app.persistence.repositories.teams_repository import TeamsBindingRepository

    factory = session_factory or async_session
    written: list[str] = []
    async with factory() as db:
        codes = list(only) if only is not None else sorted(
            {b.customer_code for b in await TeamsBindingRepository(db).list_all() if b.enabled})
        for code in codes:
            try:
                targets: list[Site | None] = [None, *(await list_sites(db, code))[:max_sites]]
                for site in targets:
                    # a site's row is read inside that site's own scope, within the enabled company
                    async with company_reader(db, code, site=site, session_factory=factory) as reader:
                        row = await compute(reader, code, site, target=target, share_limit=share_limit)
                        stamp = datetime.now(timezone.utc).timestamp()
                        await write_company_row(mirror, tracker, ROW_TYPE, code, site_id=row["site_id"],
                                                company=scoped_data.company_of(reader), payload=row,
                                                as_of=row["as_of"], now=stamp)
                written.append(code)
            except Exception:
                logger.exception("teams.site_checks_failed customer=%s", code)
                await db.rollback()
    return written
