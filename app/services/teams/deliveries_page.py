"""Chunk 357: the Teams Deliveries page's rows (picked versus delivered), mirrored every five minutes.

Two rows per site and for the whole customer, read inside the enabled company (and the site):

- `site_deliveries`: the last 7 days by departure day. The totals of three windows (today,
  yesterday, the week), every delivery, and the lost lines of those that do not match.
- `site_delivery_customers`: 30 days per customer, for the one-customer page. It is written after
  every page row and says how long it may be trusted, so a pass that cannot build it leaves the
  page whole and an old one never looks current.

Only Picked (`ConfirmPickLine`) and Loaded (`LoadDeliveryPackage`, by site and package number) have
a source. Proof of delivery and credit notes do not, so every capability is off and neither row
holds a door or money figure; the page draws its own marked examples for those. The customer,
route and departure day come from the package labels (`NewDeliveryPackage`, `PrintPackageLabel`).
The rules are in `delivery_stats.py`.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo

from sqlalchemy.ext.asyncio import AsyncSession

from app.persistence.repositories.customer_repository import get_customer_timezone
from app.services import scoped_data
from app.services.advisories.agents import stock as stock_agent
from app.services.teams import delivery_stats as ds
from app.services.report_builders import delivery_performance
from app.services.teams import delivery_explanations, stock_page
from app.services.teams.mirror import ChangeTracker, MirrorWriter, write_company_row
from app.services.teams.sites import ALL_SITES_ID, Site, company_reader, list_sites

logger = logging.getLogger(__name__)

ROW_TYPE = "site_deliveries"
CUSTOMERS_ROW_TYPE = "site_delivery_customers"
#: The page's window in departure days, and how far before a departure its picks are read.
WINDOW_DAYS = 7
PICK_MARGIN_DAYS = 3
#: The one-customer page's period.
CUSTOMER_DAYS = 30
#: A package not load-scanned this long after its last pick is missing; the Stock page's allowance.
LATE_LOAD_HOURS = stock_page.LATE_LOAD_HOURS
#: What is connected. A placeholder on the page switches off when its flag turns true.
CAPABILITIES = {"epod": False, "epod_notes": False, "epod_photos": False, "credit_notes": False}
MAX_ROW_BYTES = stock_page.MAX_ROW_BYTES
#: How long after its write a customer row may be trusted, beyond the time an unchanged row is left alone.
FRESH_GRACE_SECONDS = 900
LABEL_METHODS = ("NewDeliveryPackage", "PrintPackageLabel")
LABEL_KEYS = ("CustomerName", "CustomerPostCode", "Route", "DepartureDate")
PICK_KEYS = ("OrderNumber", "OrderLine", "PackageNumber")
_size = stock_page._size
#: What a row keeps of a delivery that matched, and what no page row needs of any delivery.
MATCHED_KEYS = ("site_id", "delivery", "customer", "route", "day", "state", "lines", "lines_loaded")
UNSHOWN_KEYS = ("key", "postcode", "lines_delivered", "lines_accepted")
#: How many lost lines a customer's mismatch keeps; the page row keeps them all.
CUSTOMER_LOST_LINES = 4


def _day(text: str | None) -> date | None:
    """A label's departure date, which the handheld sends as eight digits.

    >>> _day("20261215")
    datetime.date(2026, 12, 15)
    >>> _day(""), _day("soon")
    (None, None)
    """
    try:
        return datetime.strptime(text or "", "%Y%m%d").date()
    except ValueError:
        return None


def _quantity(value) -> Decimal:
    try:
        return Decimal(str(value)) if value is not None else Decimal(0)
    except InvalidOperation:
        return Decimal(0)


def _shown(delivery: dict) -> dict:
    """A delivery as the page row holds it: whole when it does not match or is waiting, a short
    row when it matched, and never a door step, which nothing knows yet.

    ({"state": "matched", "lost": [], "postcode": "AA1", ...}) -> only MATCHED_KEYS ;
    ({"state": "mismatch", ...}) -> everything but the key, the post code and the door steps
    """
    if delivery["state"] == "matched":
        return {key: delivery[key] for key in MATCHED_KEYS}
    return {key: value for key, value in delivery.items() if key not in UNSHOWN_KEYS}


def _customer_shown(customer: dict) -> dict:
    """A customer as the customer row holds it: the days as short lists and each mismatch with
    its first lost lines, because 30 days of every customer must fit one row.

    ({"days": [{"day": "2026-12-01", "deliveries": 1, "lines_missing": 1}], ...}) -> {"days": [["2026-12-01", 1, 1]], ...}
    """
    mismatches = []
    for d in customer["mismatches"]:
        shown = _shown(d)
        if len(shown.get("lost", [])) > CUSTOMER_LOST_LINES:
            shown = {**shown, "lost_more": len(shown["lost"]) - CUSTOMER_LOST_LINES, "lost": shown["lost"][:CUSTOMER_LOST_LINES]}
        mismatches.append(shown)
    return {**customer, "days": [[day["day"], day["deliveries"], day["lines_missing"]] for day in customer["days"]],
            "mismatches": mismatches}


async def _facts(db: AsyncSession, customer_code: str, site: Site | None, since: datetime) -> tuple[dict, list[str]]:
    """The picks, the loaded packages and the labels since the moment, and the reads that were cut.

    (BRI, 10 days) -> ({"picks": [...], "loaded": {("BRI", "P1")}, "labels": {("BRI", "35130"): {...}}}, [])
    """
    incomplete: list[str] = []

    async def read(method: str, keys: tuple[str, ...]) -> list[dict]:
        rows, is_complete = await stock_page._read(db, customer_code, method, since, site, keys=keys)
        if not is_complete:
            incomplete.append(method)
        return rows

    # Step 1: The picks as lines to follow; the site is the warehouse, in every key, because two
    # warehouses reuse delivery and package numbers
    picks = [{"site_id": r["warehouse"], "company": r["company"], "delivery": r["delivery"], "order": r["OrderNumber"] or "",
              "line": r["OrderLine"] or "", "item": r["item"], "quantity": _quantity(r["quantity"]),
              "package": r["PackageNumber"] or None, "at": r["at"]}
             for r in await read("ConfirmPickLine", PICK_KEYS) if r["delivery"]]
    loaded = {(r["warehouse"], r["PackageNumber"]) for r in await read("LoadDeliveryPackage", ("PackageNumber",))
              if r["PackageNumber"]}
    # Step 2: The labels say who a delivery is for; the latest label of a delivery wins
    labels: dict[tuple, dict] = {}
    # (a label the WMS answered with a warning names the customer just as well, so those are read
    # too, first, so that an accepted label of the same delivery wins)
    label_rows: list[dict] = []
    for method in LABEL_METHODS:
        label_rows += (await stock_page._read(db, customer_code, method, since, site, keys=LABEL_KEYS, is_accepted=False))[0]
    for method in LABEL_METHODS:
        label_rows += await read(method, LABEL_KEYS)
    for r in label_rows:
        if r["delivery"] and r["CustomerName"]:
            labels[(r["warehouse"], r["delivery"])] = {
                "customer": r["CustomerName"].strip(), "route": (r["Route"] or "").strip() or None,
                "postcode": (r["CustomerPostCode"] or "").strip() or None, "day": _day(r["DepartureDate"])}
    # Step 3: How many packing photos the warehouse took of each delivery; the pictures themselves
    # stay on the WMS server, so only their number is known
    photos: dict[tuple, int] = {}
    for r in await read("RecordPackingPhoto", ("Filename",)):
        if r["delivery"]:
            photos[(r["warehouse"], r["delivery"])] = photos.get((r["warehouse"], r["delivery"]), 0) + 1
    return {"picks": picks, "loaded": loaded, "labels": labels, "photos": photos}, incomplete


async def _deliveries(db: AsyncSession, customer_code: str, site: Site | None, now: datetime, tz: ZoneInfo,
                      days: int) -> tuple[list[dict], list[str], datetime | None]:
    """Every delivery whose day is in the last `days` days up to today, with the reads that were
    cut and the time of the newest fact read.

    (BRI, 7 days) -> ([{"delivery": "35130", "state": "mismatch", ...}, ...], [], <latest fact time>)
    """
    since = now - timedelta(days=days + PICK_MARGIN_DAYS)
    facts, incomplete = await _facts(db, customer_code, site, since)
    lines = await asyncio.to_thread(ds.lines_of, facts["picks"], facts["loaded"], now, late_hours=LATE_LOAD_HOURS)
    # Step 1: Names and units only for the lines that lost quantity, per company, because an item
    # number is a company's own and only those lines are named on the page
    lost = [ln for ln in lines if ln["missing"] > 0]
    names = await stock_agent.descriptions_of(db, customer_code, {str(ln["item"]) for ln in lost if ln["item"]}, now)
    units = await stock_agent.units_of(db, customer_code, [{"company": ln["company"], "item": ln["item"]} for ln in lost
                                                            if ln["item"]], now)
    rows = await asyncio.to_thread(ds.deliveries_of, lines, facts["labels"], names, units, tz)
    # Step 2: Keep the days of the window; a delivery departing tomorrow shows when its day comes
    today = now.date()
    first = (today - timedelta(days=days - 1)).isoformat()
    rows = [d for d in rows if first <= d["day"] <= today.isoformat()]
    # Step 3: A delivery a person marked as explained leaves the mismatches and carries its reason
    # (chunk 358); the reasons are the company's own, as the deliveries are. And every delivery
    # that is not a short row says how many packing photos the warehouse took of it
    reasons = await delivery_explanations.explanations_of(customer_code, scoped_data.company_of(db),
                                                          site.site_id if site else None)
    for d in rows:
        if d["state"] == "matched":
            continue
        d["packing_photos"] = facts["photos"].get((d["site_id"], d["delivery"]), 0)
        reason = reasons.get((d["site_id"], d["delivery"]))
        if reason and d["state"] == "mismatch":
            d.update(state="explained", explained=reason)
    newest = max((p["at"] for p in facts["picks"]), default=None)
    return rows, incomplete, newest


def fit(row: dict, *, max_bytes: int = MAX_ROW_BYTES) -> dict:
    """The row as it is when it fits; else with fewer of the deliveries that match, saying so. The
    deliveries that do not match and the totals stay whole.

    >>> fit({"deliveries": [], "windows": {}}, max_bytes=100)
    {'deliveries': [], 'windows': {}}
    """
    if _size(row) <= max_bytes:
        return row
    urgent = [d for d in row["deliveries"] if d["state"] != "matched"]
    matched = [d for d in row["deliveries"] if d["state"] == "matched"]
    # Step 1: Halve the matched deliveries until the row fits, because a row the store refuses
    # shows nothing at all, and nobody opens a delivery that matched
    while matched and _size({**row, "deliveries": urgent + matched}) > max_bytes:
        matched = matched[: len(matched) // 2]
    row["deliveries"] = urgent + matched
    row["trimmed"] = [f"matched deliveries cut to {len(matched)}"]
    return row


async def compute(db: AsyncSession, customer_code: str, site: Site | None = None, *, now: datetime | None = None) -> dict:
    """The Deliveries page's row for the whole customer or one site.

    (Site BRI) -> {"available": True, "windows": {"today": {...}, "yesterday": {...}, "week": {...}},
    "deliveries": [...]}, its warehouse only ; (no picks) -> the same shape with zeros and no delivery
    """
    # Step 1: The clock, so "today" is the warehouse's day
    tz = ZoneInfo(await get_customer_timezone(db, customer_code))
    now = (now or datetime.now(timezone.utc)).astimezone(tz)
    rows, incomplete, newest = await _deliveries(db, customer_code, site, now, tz, WINDOW_DAYS)
    # Step 2: The totals of each window from all its deliveries, before anything is cut to fit
    today, yesterday = now.date().isoformat(), (now.date() - timedelta(days=1)).isoformat()
    windows = {"today": ds.totals([d for d in rows if d["day"] == today]),
               "yesterday": ds.totals([d for d in rows if d["day"] == yesterday]),
               "week": ds.totals(rows)}
    # Step 3: Each window's delivery performance from the one builder, so the band, Home and
    # the weekly review state the same on time and went (chunk 422 part 2)
    performance = await _performance(db, customer_code, site, now.date())
    return fit({
        "available": True, "as_of": now.isoformat(), "cutoff": stock_page._iso(newest, tz),
        "site_id": site.site_id if site else ALL_SITES_ID, "scope": site.name if site else "all sites",
        "timezone": tz.key, "today": today, "yesterday": yesterday, "window_days": WINDOW_DAYS,
        "late_load_hours": LATE_LOAD_HOURS, "capabilities": dict(CAPABILITIES), "incomplete": incomplete,
        "windows": windows, "performance": performance, "deliveries_total": len(rows), "deliveries": [_shown(d) for d in rows],
    })


async def _performance(db: AsyncSession, customer_code: str, site: Site | None,
                       today: date) -> dict:
    """On time and went for today, yesterday and the page's week, by departure day.

    (BRI, 21 Dec) -> {"today": {"on_time_rate": 0.5, ...}, "yesterday": {...}, "week": {...}}
    """
    site_id = site.site_id if site else None
    spans = {"today": (today, today), "yesterday": (today - timedelta(days=1),) * 2,
             "week": (today - timedelta(days=WINDOW_DAYS - 1), today)}
    bands = {}
    for name, (start, end) in spans.items():
        report = await delivery_performance.read_in(db, customer_code, start=start, end=end,
                                                    site_id=site_id)
        bands[name] = delivery_performance.band_of(report)
    return bands


async def compute_customers(db: AsyncSession, customer_code: str, site: Site | None = None, *,
                            now: datetime | None = None) -> dict:
    """The one-customer page's row: 30 days per customer, for the whole customer or one site.

    (Site BRI) -> {"available": True, "days": 30, "customers": [{"customer": "Customer A", "deliveries": 3, ...}]}
    """
    tz = ZoneInfo(await get_customer_timezone(db, customer_code))
    now = (now or datetime.now(timezone.utc)).astimezone(tz)
    rows, incomplete, _newest = await _deliveries(db, customer_code, site, now, tz, CUSTOMER_DAYS)
    customers = await asyncio.to_thread(ds.customers_of, rows)
    row = {
        "available": True, "as_of": now.isoformat(), "site_id": site.site_id if site else ALL_SITES_ID,
        "scope": site.name if site else "all sites", "days": CUSTOMER_DAYS, "capabilities": dict(CAPABILITIES),
        "incomplete": incomplete, "customers_total": len(customers),
        "customers": [_customer_shown(c) for c in customers],
    }
    # the customers with the most mismatches are first, so the tail gives way when the row is too big
    while len(row["customers"]) > 1 and _size(row) > MAX_ROW_BYTES:
        row["customers"] = row["customers"][: len(row["customers"]) // 2]
        row["trimmed"] = [f"customers cut to {len(row['customers'])}"]
    return row


async def sweep_once(mirror: MirrorWriter, *, only: list[str] | None = None, tracker: ChangeTracker | None = None,
                     max_sites: int = 3, session_factory=None) -> list[str]:
    """Mirror the Deliveries rows (the whole customer and each active site) for every bound,
    enabled customer, or `only`; the codes written. One failure skips that customer. Every page
    row is written before any customer row, and a customer row that cannot be built is skipped
    without touching the page.

    (acme with sites BRI, LON) -> SITE#all|BRI|LON#DELIVERIES and #DELIVERYCUSTOMERS ; (mirror down) -> []
    """
    from app.config.database import async_session
    from app.persistence.repositories.teams_repository import TeamsBindingRepository

    factory = session_factory or async_session
    fresh_for = int((tracker.max_age_seconds if tracker else 0) + FRESH_GRACE_SECONDS)
    written: list[str] = []
    async with factory() as db:
        codes = list(only) if only is not None else sorted(
            {b.customer_code for b in await TeamsBindingRepository(db).list_all() if b.enabled})
        for code in codes:
            try:
                targets: list[Site | None] = [None, *(await list_sites(db, code))[:max_sites]]
                # Step 1: The page rows of every site first, because they are what the page opens on
                for site in targets:
                    async with company_reader(db, code, site=site, session_factory=factory) as reader:
                        row = await compute(reader, code, site)
                        await write_company_row(mirror, tracker, ROW_TYPE, code, site_id=row["site_id"],
                                                company=scoped_data.company_of(reader), payload=row,
                                                as_of=row["as_of"], now=datetime.now(timezone.utc).timestamp())
                written.append(code)
            except Exception:
                logger.exception("teams.deliveries_page_failed customer=%s", code)
                await db.rollback()
                continue
            # Step 2: The customer rows after them, each on its own: a failure here costs only the
            # one-customer page of that site, and its row says for how long it may be trusted
            for site in targets:
                try:
                    async with company_reader(db, code, site=site, session_factory=factory) as reader:
                        row = {**await compute_customers(reader, code, site), "fresh_for_seconds": fresh_for}
                        await write_company_row(mirror, tracker, CUSTOMERS_ROW_TYPE, code, site_id=row["site_id"],
                                                company=scoped_data.company_of(reader), payload=row,
                                                as_of=row["as_of"], now=datetime.now(timezone.utc).timestamp())
                except Exception:
                    logger.exception("teams.delivery_customers_failed customer=%s site=%s", code,
                                     site.site_id if site else ALL_SITES_ID)
                    await db.rollback()
    return written


async def mirror_site(mirror: MirrorWriter, customer_code: str, site_id: str, *, session_factory=None) -> None:
    """Rewrite the page's row of one site and of the whole customer now, for a change a person
    just made (a delivery marked as explained), so the page shows it before the next sweep.

    ("acme", "BRI") -> SITE#BRI#DELIVERIES and SITE#all#DELIVERIES written with no tracker
    """
    from app.config.database import async_session

    factory = session_factory or async_session
    async with factory() as db:
        sites = {s.site_id: s for s in await list_sites(db, customer_code)}
        for site in (sites.get(site_id), None):
            if site is None and site_id not in sites and site_id:
                continue
            async with company_reader(db, customer_code, site=site, session_factory=factory) as reader:
                row = await compute(reader, customer_code, site)
                await write_company_row(mirror, None, ROW_TYPE, customer_code, site_id=row["site_id"],
                                        company=scoped_data.company_of(reader), payload=row,
                                        as_of=row["as_of"], now=datetime.now(timezone.utc).timestamp())
