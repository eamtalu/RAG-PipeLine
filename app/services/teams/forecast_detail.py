"""Step 30 (chunk 208): the Teams Forecast page's row, mirrored every five minutes per site.

The web app's Forecast page (`matrix-log-explorer`, `/matrix/forecast`) reads `/analytics/forecast/*`.
The Teams tab cannot reach this server, so the consumer calls the very functions behind those routes
and mirrors what they return into one `site_forecast` row per site and for the whole customer
("all"): the two pages are built from one source and can never disagree. Each point keeps only the
fields the charts read, and `fit` drops the least needed panels if a row would not fit an item.

Every forecast series exists per warehouse, so a site's row reads its own series; pickers per hour,
the shifts, the transactions, the items and the accuracy exist for the whole customer only, and the
row names them in `all_sites_panels` so the page labels them "all sites" rather than the site's.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1 import analytics_forecast as web
from app.services.analytics_forecast import run_store
from app.services.teams.home_forecast import NO_RUN_NOTE
from app.services import scoped_data
from app.services.advisories.agents import stock as stock_agent
from app.services.teams.mirror import ChangeTracker, MirrorWriter, write_company_row
from app.services.teams.sites import ALL_SITES_ID, Site, company_reader, list_sites
from app.settings import settings

logger = logging.getLogger(__name__)

ROW_TYPE = "site_forecast"
#: The windows of the web page (ForecastPage.tsx BACK and HOURS_BACK), so the charts span the same buckets.
DAYS_BACK, WEEKS_BACK, MONTHS_BACK, HOURS_BACK = 28, 12, 6, 72
METRICS = ("lines", "units")
GRAINS = ("day", "week", "month")
#: The items the page lists, biggest first; the page sorts and searches within them.
ITEMS_LIMIT = 100
#: The fields of a point the charts read (matrix-log-explorer `toFcPoints`); the rest stay home.
POINT_FIELDS = ("target", "actual", "actual_to_date", "partial", "p10", "p50", "p90", "horizon", "model", "scored")
#: Below DynamoDB's 400 KB item limit, with room for the key and the envelope.
MAX_ROW_BYTES = 350_000
#: What `fit` gives up first when a row is too big, and what it leaves in its place.
TRIM_ORDER: tuple[tuple[str, Any], ...] = (("items", []), ("by_transaction", {}))
#: The two panels a site's row holds from the site's own forecast (chunk 295), and names instead
#: when the site has no forecast of its own yet. A site's row never holds the company-wide ones
#: (chunk 289), so a person of one site never sees a company-wide forecast section.
SITE_PANELS = ["by_transaction", "items"]


#: What a site's row says in the hours between the rollout of site forecasts and the first run.
NEXT_RUN_REASON = "This site's forecast by item and by transaction is made by the next nightly run."


def withheld_reason(days: int, needed: int) -> str:
    """Why a site's row has no forecast by item and by transaction, in words for the page.

    >>> withheld_reason(6, 14)
    'This site has 6 days of picking so far; a forecast by item and by transaction needs 14.'
    >>> withheld_reason(0, 14)
    'This site has no picking yet; a forecast by item and by transaction needs 14 days.'
    """
    if days <= 0:
        return f"This site has no picking yet; a forecast by item and by transaction needs {needed} days."
    return (f"This site has {days} day{'s' if days != 1 else ''} of picking so far; a forecast by item and by "
            f"transaction needs {needed}.")


def slim(point: dict) -> dict:
    """One chart point with only the fields the page reads.

    >>> slim({"target": "2026-10-05", "start": "2026-10-05", "actual": "60", "actual_to_date": None, "partial": False,
    ...       "p10": None, "p50": None, "p90": None, "horizon": None, "model": None, "scored": False, "predicted_at": None})["actual"]
    '60'
    >>> sorted(slim({k: None for k in POINT_FIELDS + ("start", "end")})) == sorted(POINT_FIELDS)
    True
    """
    return {k: point.get(k) for k in POINT_FIELDS}


def _size(row: dict) -> int:
    return len(json.dumps(row, default=str).encode())


def fit(row: dict, *, max_bytes: int = MAX_ROW_BYTES) -> dict:
    """The row as it is when it fits, else without the items, then without the transactions, saying
    what it left out, so a busy customer's row is still written rather than refused by DynamoDB.

    >>> fit({"items": [1]}, max_bytes=100)
    {'items': [1]}
    >>> fit({"items": ["x" * 200]}, max_bytes=100)
    {'items': [], 'trimmed': ['items']}
    """
    if _size(row) <= max_bytes:
        return row
    out, trimmed = dict(row), []
    for key, empty in TRIM_ORDER:
        if key in out and out[key]:
            out[key] = empty
            trimmed.append(key)
            if _size({**out, "trimmed": trimmed}) <= max_bytes:
                break
    out["trimmed"] = trimmed
    return out


async def _series(db: AsyncSession, cc: str, metric: str, kind: str, subject: str, *,
                  warehouse: str | None = None) -> dict:
    return await web.read_series(metric=metric, subject_kind=kind, subject=subject, grains=",".join(GRAINS),
                                 days_back=DAYS_BACK, weeks_back=WEEKS_BACK, months_back=MONTHS_BACK,
                                 hours_back=HOURS_BACK, horizon="latest", warehouse=warehouse, customer=cc, db=db)


def _grains(series: dict) -> dict[str, list[dict]]:
    return {g: [slim(p) for p in series["grains"][g]["points"]] for g in GRAINS}


def with_names(items: list[dict], names: dict[str, str], units: dict[tuple, str], company: str | None) -> list[dict]:
    """The items with their description and unit (chunk 356): the company's own, because an item
    number is a company's own; an item the lookups do not know gets None for each, never a guess.

    >>> with_names([{"item_number": "1"}], {"1": "SAMPLE ITEM"}, {("701", "1"): "KG"}, "701")
    [{'item_number': '1', 'name': 'SAMPLE ITEM', 'unit': 'KG'}]
    >>> with_names([{"item_number": "1"}], {}, {("702", "1"): "EA"}, "701")
    [{'item_number': '1', 'name': None, 'unit': None}]
    """
    return [{**it, "name": names.get(str(it["item_number"])), "unit": units.get((company, str(it["item_number"])))}
            for it in items]


async def _named(db: AsyncSession, customer_code: str, items: list[dict]) -> list[dict]:
    """The items with names and units, or with None for both when the lookups cannot be read:
    the names help a person, and the forecast must not be lost for them.

    (items, lookups readable) -> named items ; (a lookup read fails) -> items with name and unit None
    """
    company = scoped_data.company_of(db)
    numbers = {str(it["item_number"]) for it in items}
    now = datetime.now(timezone.utc)
    try:
        names = await stock_agent.descriptions_of(db, customer_code, numbers, now)
        units = await stock_agent.units_of(db, customer_code, [{"company": company, "item": n} for n in numbers], now)
    except Exception:
        logger.warning("forecast_detail.item_names_unreadable customer=%s", customer_code, exc_info=True)
        await db.rollback()
        names, units = {}, {}
    return with_names(items, names, units, company)


async def compute(db: AsyncSession, customer_code: str, site: Site | None = None, *,
                  now: datetime | None = None) -> dict:
    """The Forecast page's row for the whole customer or one site, or the "no run yet" row.

    (customer with a run) -> {"available": True, "series": {...}, "heatmap": {...}, ...} ;
    (Site BRI) -> its warehouse's series, accuracy, pickers and heat map, and its own items and
    transaction types (chunk 295), or the reason it has none yet ; (no run) -> {"available": False, ...}
    """
    # Step 1: Say plainly that there is nothing yet, because a page of empty charts reads as zero demand
    stamp = (now or datetime.now(timezone.utc)).isoformat()
    if await run_store.latest_completed(db, customer_code) is None:
        return {"available": False, "note": NO_RUN_NOTE, "as_of": stamp,
                "site_id": site.site_id if site else ALL_SITES_ID, "scope": site.name if site else "all sites"}
    kind, subject = ("warehouse", site.site_id) if site is not None else ("total", "total")
    # Step 2: The series of the page's main chart and tiles, for the site when one is asked
    main = {m: await _series(db, customer_code, m, kind, subject) for m in METRICS}
    lines = main["lines"]
    history = lines["grains"]["day"]
    # Step 3: The panels the forecast keeps per warehouse too, read for the page's own subject,
    # so a site's accuracy, pickers and heat map are that site's and not the company's
    hourly = await web.read_series(metric="pickers", subject_kind=kind, subject=subject, grains="hour",
                                   days_back=DAYS_BACK, weeks_back=WEEKS_BACK, months_back=MONTHS_BACK,
                                   hours_back=HOURS_BACK, horizon="latest", customer=customer_code, db=db)
    accuracy = await web.read_accuracy(metric="lines", subject_kind=kind, subject=subject, grain="day",
                                       customer=customer_code, db=db)
    heatmap = await web.read_heatmap(week="next", subject_kind=kind, subject=subject, customer=customer_code, db=db)
    status = await web.read_status(customer=customer_code, db=db)
    # Step 4: The items and the transaction types: the company's for the whole customer, the
    # site's own for a site. A site whose own history is too short has none, and the row says
    # why instead of showing the company's, which a person of one site must not see
    warehouse = site.site_id if site is not None else None
    latest = status.get("latest_run") or {}
    short = ((latest.get("detail") or {}).get("history") or {}).get("sites_without_history")
    items = await web.list_items(metric="units", horizon="1w", sort="volume", limit=ITEMS_LIMIT, after=None,
                                 q=None, warehouse=warehouse, customer=customer_code, db=db)
    by_transaction: dict[str, list[dict]] = {metric: [] for metric in METRICS}
    for metric in METRICS:
        subjects = await web.list_subjects(subject_kind="transaction_name", metric=metric, limit=web.ITEMS_MAX,
                                           warehouse=warehouse, customer=customer_code, db=db)
        by_transaction[metric] = [
            {"key": s["subject"],
             "series": _grains(await _series(db, customer_code, metric, "transaction_name", s["subject"],
                                             warehouse=warehouse))}
            for s in subjects["subjects"]]
    has_own = bool(items["items"]) or any(by_transaction.values())
    withheld = SITE_PANELS if site is not None and not has_own else []
    reason = None
    if withheld:
        # a run made before site forecasts existed says nothing about the sites: the next one will
        reason = (NEXT_RUN_REASON if short is None else
                  withheld_reason(int(short.get(site.site_id, 0)), settings.analytics_forecast_min_history_days))
    # Step 5: One row, trimmed only if it would not fit, so DynamoDB never refuses the write
    row = {
        "available": True, "as_of": stamp,
        "site_id": site.site_id if site else ALL_SITES_ID, "scope": site.name if site else "all sites",
        # no panel of a site's row is read for all sites any more; the field stays for the page
        "all_sites_panels": [], "withheld_panels": withheld, "withheld_reason": reason,
        "timezone": lines["timezone"], "today": lines["today"], "as_of_date": lines["as_of_date"],
        "history_from": history.get("history_from"), "steady_from": history.get("steady_from"),
        "latest_run": lines["latest_run"],
        "status": {"model_version": status["model_version"], "run_hour_local": status["run_hour_local"],
                   "worker_enabled": status["worker_enabled"],
                   "latest_run": {**{k: latest.get(k) for k in ("status", "as_of_date", "finished_at", "model_version", "error")},
                                  # the page's confidence and model tiles read these two of the run's detail
                                  "history_days": ((latest.get("detail") or {}).get("history") or {}).get("days"),
                                  "warnings": list((latest.get("detail") or {}).get("warnings") or [])[:3]}
                   if latest else None},
        "series": {m: _grains(main[m]) for m in METRICS},
        "hourly_pickers": [slim(p) for p in hourly["grains"]["hour"]["points"]],
        "accuracy": accuracy, "heatmap": heatmap, "items": await _named(db, customer_code, items["items"]),
        "by_transaction": by_transaction,
    }
    return fit(row)


async def sweep_once(mirror: MirrorWriter, *, only: list[str] | None = None, tracker: ChangeTracker | None = None,
                     max_sites: int = 3, session_factory=None) -> list[str]:
    """Mirror the Forecast page's rows (the whole customer and each active site, at most `max_sites`)
    for every bound, enabled customer, or `only`; the codes written. One failure skips that customer.

    (acme with sites BRI, LON) -> SITE#all#FORECAST, SITE#BRI#FORECAST, SITE#LON#FORECAST ; (mirror down) -> []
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
                # Step 1: The whole customer first, then each site in switcher order, capped because
                # every site costs a full set of forecast reads
                targets: list[Site | None] = [None, *(await list_sites(db, code))[:max_sites]]
                # the rows are read inside the data space's enabled company (chunk 286), never across companies
                for site in targets:
                    # a site's row is read inside that site's own scope (chunk 289)
                    async with company_reader(db, code, site=site, session_factory=factory) as reader:
                        row = await compute(reader, code, site)
                        stamp = datetime.now(timezone.utc).timestamp()
                        await write_company_row(mirror, tracker, ROW_TYPE, code, site_id=row["site_id"],
                                                company=scoped_data.company_of(reader), payload=row,
                                                as_of=row["as_of"], now=stamp)
                written.append(code)
            except Exception:
                logger.exception("teams.forecast_detail_failed customer=%s", code)
                await db.rollback()
    return written
