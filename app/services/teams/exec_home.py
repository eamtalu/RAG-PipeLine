"""The executive Home of the eSmart Eye Teams app (stage D, step 7d, screen 02): the operation
across every site for a period, from the same settled rows the supervisor's Home reads.

Four periods (today, this week, the last 30 days, the last 90 days), each with the whole customer
and every site: fill rate and its change against the period before, on-time dispatch from the
closed at-risk departures, lines, releases, deliveries and pickers; the 30-day fill-rate series
per site for the chart; the decisions waiting (the pending approvals). Mirrored under
`EYE#<customer>` / `EXEC#HOME` every few minutes by the consumer. The weekly brief is not computed
here (the Insight agent is a later step); the open advisories are counted from the advisories
table (step 9).
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo

from sqlalchemy.ext.asyncio import AsyncSession

from app.persistence.repositories.customer_repository import get_customer_timezone
from app.services import access
from app.services.analytics.settle_reads import ReadProblem, UnknownSettlement
from app.services.analytics_agent.tools import aggregate_releases
from app.services.report_builders import delivery_performance
from app.services.report_builders import fill_rate as fill_rate_builder
from app.services import scoped_data
from app.services.teams.mirror import ChangeTracker, MirrorWriter, write_company_row
from app.services.teams.sites import ALL_SITES_ID, Site, company_reader, list_sites, with_site

logger = logging.getLogger(__name__)

PERIODS = ("today", "week", "month", "quarter")
PERIOD_LABELS = {"today": "Today", "week": "This week", "month": "Month", "quarter": "Quarter"}
SERIES_DAYS = 30
PICKERS_CAP = 500


def period_windows(local_now: datetime, period: str) -> tuple[datetime, datetime, datetime, datetime]:
    """The current window and the same stretch of the period before it, on the warehouse's clock:
    this week so far against last week to the same weekday and time.

    >>> now = datetime(2026, 11, 13, 9, 30, tzinfo=timezone.utc)  # a Friday
    >>> s, e, ps, pe = period_windows(now, "week")
    >>> s.isoformat(), e == now, ps.isoformat(), pe == now - timedelta(days=7)
    ('2026-11-09T00:00:00+00:00', True, '2026-11-02T00:00:00+00:00', True)
    >>> period_windows(now, "today")[0].isoformat()
    '2026-11-13T00:00:00+00:00'
    """
    midnight = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
    if period == "today":
        start, back = midnight, timedelta(days=1)
    elif period == "week":
        start, back = midnight - timedelta(days=local_now.weekday()), timedelta(days=7)
    elif period == "month":
        start, back = midnight - timedelta(days=30), timedelta(days=30)
    elif period == "quarter":
        start, back = midnight - timedelta(days=90), timedelta(days=90)
    else:
        raise ValueError(f"unknown period {period!r}")
    return start, local_now, start - back, local_now - back


def range_text(start: datetime, end: datetime) -> str:
    """The period as the heading says it.

    >>> range_text(datetime(2026, 11, 9), datetime(2026, 11, 13, 17, 11))
    '9 – 13 November · figures to 17:11'
    >>> range_text(datetime(2026, 10, 14), datetime(2026, 11, 13, 9, 0))
    '14 October – 13 November · figures to 09:00'
    """
    if start.month == end.month:
        days = f"{start.day} – {end.day} {end.strftime('%B')}"
    else:
        days = f"{start.day} {start.strftime('%B')} – {end.day} {end.strftime('%B')}"
    return f"{days} · figures to {end.strftime('%H:%M')}"


def _dec(value) -> Decimal:
    try:
        return Decimal(str(value)) if value is not None else Decimal(0)
    except InvalidOperation:
        return Decimal(0)


async def site_fill_report(db: AsyncSession, cc: str, site: Site | None, start: datetime,
                           end: datetime) -> fill_rate_builder.FillRateReport | None:
    """The fill-rate report of one site (or every site) over the window, read from the one
    fill-rate builder in the caller's session (chunk 420); None when the rules were edited.

    (BRI today: milk 10/12, bread 10/8, cheese 1/0.5 KG) -> report with fill 0.767
    """
    try:
        return await fill_rate_builder.read_in(db, cc, start=start, end=end,
                                               site_id=site.site_id if site else None)
    except fill_rate_builder.DefinitionChanged as edited:
        logger.warning("home.fill_rate_refused customer=%s problems=%s", cc, edited.problems)
        return None


async def site_fill_rate(db: AsyncSession, cc: str, site: Site | None, start: datetime,
                         end: datetime) -> float | None:
    """The builder's fill rate of one site (or every site), so Home, the all-sites view and the
    site checks show the Stock page's figure; None when nothing was ordered or the rules were
    edited. (BRI today) -> 0.767 ; (no pick lines) -> None"""
    report = await site_fill_report(db, cc, site, start, end)
    return None if report is None else report.fill_rate


async def on_time_bands(db: AsyncSession, cc: str, site: Site | None,
                        spans: dict[str, tuple[datetime, datetime]]) -> dict[str, dict]:
    """On time for windows compared side by side, from one read in one snapshot, so a held
    allowance edited between them never makes a change (review of chunk 422 part 2); each window
    holds the departures in [start, end).

    (BRI, {"cur": this week, "prev": the week before}) -> {"cur": {"on_time_rate": 0.93, ...},
    "prev": {...}} ; a departure at the split instant -> "cur" only
    """
    reports = await delivery_performance.read_windows_in(
        db, cc, windows=spans, site_id=site.site_id if site else None)
    return {name: delivery_performance.band_of(report) for name, report in reports.items()}


async def compared_metrics(db: AsyncSession, cc: str, site: Site | None,
                           current: tuple[datetime, datetime], previous: tuple[datetime, datetime], *,
                           with_previous_pickers: bool) -> tuple[dict, dict]:
    """A window's figures and the window before's, their on time read together so a change
    between them is never made by a settings edit (review of chunk 422 part 2). Home, the
    all-sites view and the Site Performance routine compare this way.

    (BRI, this week, the week before) -> ({"on_time": 0.93, ...}, {"on_time": 0.91, ...})
    """
    bands = await on_time_bands(db, cc, site, {"cur": current, "prev": previous})
    now_figures = await window_metrics(db, cc, site, *current, with_pickers=True, delivered=bands["cur"])
    before = await window_metrics(db, cc, site, *previous, with_pickers=with_previous_pickers,
                                  delivered=bands["prev"])
    return now_figures, before


async def window_metrics(db: AsyncSession, cc: str, site: Site | None, start: datetime, end: datetime, *,
                   with_pickers: bool, delivered: dict | None = None) -> dict:
    """One site's (or the customer's) figures over a window: fill rate, on-time dispatch, lines,
    deliveries and, when asked, the distinct pickers. Also read by the all-sites view (step 34).

    (BRI, this week) -> {"fill_rate": 0.971, "on_time": 0.93, "departures": 100, "left_behind": 2, "lines": ..., ...}
    """
    args = {"start": start.isoformat(), "end": end.isoformat()}
    totals = await aggregate_releases(db, with_site(dict(args), site), cc)
    row = (totals.get("rows") or [{}])[0]
    pickers = 0
    if with_pickers:
        by_picker = await aggregate_releases(
            db, with_site({**args, "group_by": ["user_name"], "limit": PICKERS_CAP}, site), cc)
        pickers = len(by_picker.get("rows") or [])
    # on time from the one delivery builder with the site's held allowance, over the departures
    # in [start, end); a caller comparing two windows reads both at once and passes its band
    # (chunk 422 part 2)
    band = delivered or (await on_time_bands(db, cc, site, {"window": (start, end)}))["window"]
    return {
        "fill_rate": await site_fill_rate(db, cc, site, start, end),
        "on_time": band["on_time_rate"],
        "departures": band["judged"],
        "left_behind": band["missed"],
        "lines": int(totals.get("total_rows") or 0),
        "deliveries": int(row.get("deliveries") or 0),
        "pickers": pickers,
    }


async def daily_fill_rates(db: AsyncSession, cc: str, site: Site | None, start: datetime, end: datetime) -> dict[str, float | None]:
    """Fill rate per day over the window from the one fill-rate builder, in one read (chunk 420):
    {"2026-11-07": 0.971, ...}; a day with no rows is absent."""
    return await fill_rate_series(db, cc, site, start, end, "day")


async def fill_rate_series(db: AsyncSession, cc: str, site: Site | None, start: datetime,
                           end: datetime, bucket: str) -> dict[str, float | None]:
    """Fill rate per local day or week from the builder; {} when the rules were edited, so the
    chart says nothing rather than a figure by other rules.

    (BRI, 14 days, "day") -> {"2026-12-08": 0.97, ...} ; (edited rules) -> {}
    """
    try:
        reports = await fill_rate_builder.series_in(
            db, cc, start=start, end=end, site_id=site.site_id if site else None, bucket=bucket)
    except fill_rate_builder.DefinitionChanged as edited:
        logger.warning("home.fill_series_refused customer=%s problems=%s", cc, edited.problems)
        return {}
    return {label: report.fill_rate for label, report in reports.items()}


async def compute(db: AsyncSession, customer_code: str, *, now: datetime | None = None,
                  target: float = 0.98, max_sites: int = 3, people_db: AsyncSession | None = None) -> dict | None:
    """The executive Home for one customer, or None when it has no pick_release settlement. The
    approvals waiting are about people, not about a company's data, so a caller whose `db` is
    limited to a company passes an open `people_db` for them (chunk 286).

    (customer with sites BRI, LON) -> {"periods": {"week": {"all": {...}, "sites": {"BRI": {...},
    "LON": {...}}}, ...}, "series": {...}, "decisions": [...], ...}
    """
    now = now or datetime.now(timezone.utc)
    tz = ZoneInfo(await get_customer_timezone(db, customer_code))
    local_now = now.astimezone(tz)
    sites = (await list_sites(db, customer_code))[:max_sites]
    targets: list[tuple[str, Site | None]] = [(ALL_SITES_ID, None)] + [(s.site_id, s) for s in sites]
    periods: dict[str, dict] = {}
    try:
        # Step 1: Every period for every target, the period before it for the change; pickers only
        # for the current window, because the count is the expensive read
        for period in PERIODS:
            start, end, prev_start, prev_end = period_windows(local_now, period)
            entry = {"label": PERIOD_LABELS[period], "range_text": range_text(start, end), "all": None, "sites": {}}
            for site_id, site in targets:
                current, previous = await compared_metrics(db, customer_code, site, (start, end),
                                                           (prev_start, prev_end),
                                                           with_previous_pickers=False)
                metrics = {**current, "fill_rate_prev": previous["fill_rate"], "on_time_prev": previous["on_time"],
                           "lines_prev": previous["lines"]}
                if site is None:
                    entry["all"] = metrics
                else:
                    entry["sites"][site_id] = metrics
            periods[period] = entry
        # Step 2: The 30-day series per target, for the chart
        series_start = local_now.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=SERIES_DAYS - 1)
        labels = [(series_start + timedelta(days=i)).date().isoformat() for i in range(SERIES_DAYS)]
        series: dict = {"labels": labels, "all": [], "sites": {}}
        for site_id, site in targets:
            by_day = await daily_fill_rates(db, customer_code, site, series_start, local_now)
            values = [by_day.get(day) for day in labels]
            if site is None:
                series["all"] = values
            else:
                series["sites"][site_id] = values
    except UnknownSettlement:
        return None
    except ReadProblem as exc:
        logger.warning("executive home for %s could not be read: %s", customer_code, exc.problems)
        return None
    # Step 3: The decisions waiting are the pending approvals; the advisories are what the agents
    # hold open (step 9), by severity and site; the brief is later
    decisions = [
        {"reference": a.reference, "kind": a.kind, "title": a.title, "detail": a.detail,
         "requested_by_name": a.requested_by_name, "created_at": a.created_at.isoformat()}
        for a in await access.pending_approvals(people_db or db, customer_code)
    ]
    return {
        "customer_code": customer_code,
        "as_of": now.isoformat(),
        "target_fill_rate": target,
        "sites": [{"site_id": s.site_id, "name": s.name} for s in sites],
        "periods": periods,
        "series": series,
        "decisions": decisions,
        "advisories": await advisories_summary(db, customer_code),
        # STUB: the Insight agent (MISSING.md) is not built
        "brief": {"text": None, "note": "The weekly brief is written by an Insight agent that is not built yet."},
    }


async def advisories_summary(db: AsyncSession, customer_code: str) -> dict:
    """The open advisories as the executive Home shows them: counts by severity, per site, and
    the HIGH ones by title, worst first.

    (2 open: one high at BRI, one medium at LON) -> {"open": 2, "high": 1, "medium": 1, "low": 0,
    "by_site": {"BRI": {...}, "LON": {...}}, "top": [the high one]}
    """
    from app.services.advisories import store as advisories_store

    rows = [r for r in await advisories_store.live_rows(db, customer_code) if r.status == "open"]
    by_site: dict[str, dict] = {}
    for r in rows:
        site = by_site.setdefault(r.site_id or ALL_SITES_ID, {"open": 0, "high": 0})
        site["open"] += 1
        site["high"] += int(r.severity == "high")
    return {
        "open": len(rows),
        "high": sum(r.severity == "high" for r in rows),
        "medium": sum(r.severity == "medium" for r in rows),
        "low": sum(r.severity == "low" for r in rows),
        "by_site": by_site,
        "top": [{"id": str(r.id), "agent": r.agent, "severity": r.severity, "site_id": r.site_id,
                 "title": r.title, "impact": r.impact} for r in rows[:5]],
    }


async def sweep_once(mirror: MirrorWriter, *, only: list[str] | None = None,
                     tracker: ChangeTracker | None = None, target: float = 0.98, max_sites: int = 3,
                     session_factory=None) -> list[str]:
    """Compute and mirror the executive Home of every bound, enabled customer (or of `only`); the
    codes written. One failure does not stop the rest."""
    from app.config.database import async_session
    from app.persistence.repositories.teams_repository import TeamsBindingRepository

    factory = session_factory or async_session
    written: list[str] = []
    async with factory() as db:
        if only is None:
            codes = sorted({b.customer_code for b in await TeamsBindingRepository(db).list_all() if b.enabled})
        else:
            codes = list(only)
        for code in codes:
            try:
                # the rows are read inside the data space's enabled company (chunk 286), never across companies
                async with company_reader(db, code, session_factory=factory) as reader:
                    company = scoped_data.company_of(reader)
                    payload = await compute(reader, code, target=target, max_sites=max_sites, people_db=db)
                if payload is None:
                    continue
                stamp = datetime.now(timezone.utc).timestamp()
                await write_company_row(mirror, tracker, "exec_home", code, company=company, payload=payload,
                                        as_of=payload["as_of"], now=stamp)
                written.append(code)
            except Exception:
                logger.exception("executive home for %s failed", code)
    return written

