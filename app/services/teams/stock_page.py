"""Chunk 344: the Teams Stock page's row, mirrored every five minutes per site.

The page answers a warehouse supervisor's stock questions from what the handhelds reported: what was
counted, picked, load-scanned, received and wasted, where the system last said stock is, and which
records do not reconcile. Everything is in the item's own unit (EA, KG, CS): this data holds no stock
cost, so the row carries no money figure, and a count gap is an exception to check, not a proven loss.

The exceptions come in groups that are never netted against each other: unresolved shortages,
unresolved overages, recording errors (a miscount the recount cleared, stock counted on the wrong
lot), posted count adjustments, recorded waste, and packages picked but never load-scanned. Count
gaps are judged with the stock agent's own rules (`advisories/levels.py`), so this page and the
Issues page cannot disagree about what a gap is.

One read of the last 7 days per kind of fact serves both windows (today, last 7 days). The
arithmetic runs in a worker thread, because the consumer answers Teams questions on the same loop.

Each window also carries `fill`: the fill-rate report (chunk 410,
`app/services/report_builders/fill_rate.py`), the one calculation of fill rate and lines
fulfilled in full that answers and reviews will read too; None where the data space has no pick
settlement.
"""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.persistence.models.analytics_fact import AnalyticsFact
from app.persistence.repositories.customer_repository import get_customer_timezone
from app.services import scoped_data
from app.services.advisories import level_settings, levels
from app.services.advisories.agents import stock as stock_agent
from app.services.analytics.settle_reads import ReadProblem, UnknownSettlement
from app.services.report_builders import fill_rate
from app.services.teams import stock_stats as ss
from app.services.teams.mirror import ChangeTracker, MirrorWriter, write_company_row
from app.services.teams.sites import ALL_SITES_ID, Site, company_reader, list_sites

logger = logging.getLogger(__name__)

ROW_TYPE = "site_stock"
WINDOWS = ("today", "week")
WINDOW_DAYS = 7
#: Count lines are read this much further back, so a session begun before the window keeps its lots.
COUNT_MARGIN_DAYS = 2
#: A runaway guard per kind of fact: live has about 5,500 pick lines a week (15 Dec 2026).
MAX_ROWS = 60_000
#: A package with no load scan this long after its last pick is late (to confirm with the site).
LATE_LOAD_HOURS = 24
#: The movements shown under an exception: the ones at its location in the days before the count.
TRAIL_DAYS = 2
TRAIL_SHOWN = 12
GROUP_ROWS = 100
#: A late package is a short row (about 250 bytes) and the page promises "Show all", so every one
#: is sent; a runaway list is still cut by fit().
LATE_ROWS = 1_000
#: The count groups whose rows carry a level, so the page can say "23 high" past the rows it lists.
LEVELLED = ("shortages", "overages", "posted")
#: What is connected beyond the handhelds. False here until a feed exists; the page shows its
#: example cards while a flag is false and removes them when it turns true.
CAPABILITIES = {"stock_cost": False, "wms_ledger": False}
#: The count pairs and the uncounted locations listed to investigate, largest first.
INVESTIGATE_ROWS = 50
LOCATION_ROWS = 200
ITEMS_PER_LOCATION = 8
#: Below DynamoDB's 400 KB item limit, with room for the key and the envelope.
MAX_ROW_BYTES = 350_000
GROUPS = ("shortages", "overages", "recording_errors", "posted", "waste", "late")
UNITS_NOTE = "Figures are in each item's own unit (EA, KG, CS). No item prices are connected."
SEVERITY_ORDER = {"high": 0, "medium": 1, "low": 2, None: 3}
#: The list each kind of count event goes in.
GROUP_OF = {"shortage": "shortages", "overage": "overages", "recording_error": "recording_errors", "posted": "posted"}

#: The attribute keys each read needs, so a sweep never carries whole JSON documents.
KEYS = {
    "ReportCount": ("Location", "LotNumber", "CountedQuantity", "BalanceQuantity", "InventoryNumber", "EmployeeName"),
    "ConfirmPickLine": ("PackageNumber", "ExpectedQuantity"),
    "LoadDeliveryPackage": ("PackageNumber",),
    "StockMove": ("Location", "Quantity"),
    "StockMoveToWaste": ("Location", "Quantity"),
    "ReceiptPO": ("Quantity", "PurchaseOrderUoM", "Location"),
    "GetSummarisedBalanceDetails": ("Location", "resp.QuantityOnHand", "resp.StockZone"),
}


# ============================================================== reads


async def _read(db: AsyncSession, customer_code: str, method: str, since: datetime, site: Site | None, *,
                keys: tuple[str, ...] | None = None, is_accepted: bool = True) -> tuple[list[dict], bool]:
    """The accepted facts of one method since the moment, oldest first, and whether all were read.
    `keys` names other attributes to read; `is_accepted=False` reads the refused calls instead.

    ("StockMove", 7 days, BRI) -> ([{"at": ..., "item": "100647", "to_location": "A01B", "Quantity": "36"}], True)
    """
    f = AnalyticsFact
    keys = keys or KEYS[method]
    where = [f.customer_code == customer_code, f.method == method, f.event_time >= since,
             f.status == "success" if is_accepted else f.status != "success"]
    if site is not None:
        where.append(f.warehouse == site.site_id)
    if method == "ConfirmPickLine":
        # an attempt carries no quantity; only a pick moved stock
        where.append(f.quantity_classification == "pick")
    rows = (await db.execute(
        select(f.event_time, f.company, f.warehouse, f.item_number, f.lot_number, f.from_location, f.to_location,
               f.quantity, f.delivery_number, f.user_name, *(f.attributes[k].astext for k in keys))
        .where(*where).order_by(f.event_time).limit(MAX_ROWS + 1))).all()
    names = ("at", "company", "warehouse", "item", "lot", "from_location", "to_location", "quantity", "delivery",
             "user", *keys)
    return [dict(zip(names, row)) for row in rows[:MAX_ROWS]], len(rows) <= MAX_ROWS


async def _settings(db: AsyncSession, customer_code: str) -> dict:
    """The stock level settings of the company this session reads within, or the defaults when
    they cannot be read. A session limited to a company refuses the settings table, which is
    configuration and not on the data registry's list, so they are read through a short open
    session, for exactly that company (chunk 354).

    (a session of company 701) -> 701's settings by scope ; (a closed scope) -> {} ; (a plain session) -> its space's
    """
    from app.config.database import async_session

    try:
        # Step 1: A plain session (a test, a system caller) reads them itself
        if not scoped_data.is_limited(db):
            return await level_settings.settings_of(db, customer_code)
        # Step 2: A closed scope reads no company's rows, so it gets no company's settings either;
        # a data space that has no company at all reads the settings stored without one
        scope = db.info[scoped_data.session.SCOPE]
        if scope.is_closed:
            return {}
        async with async_session() as open_db:
            return await level_settings.settings_of(open_db, customer_code, scope.company)
    except Exception:
        logger.warning("stock_page.settings_unreadable customer=%s", customer_code, exc_info=True)
        return {}


# ============================================================== the panels (pure, in a thread)


def _iso(moment: datetime | None, tz: ZoneInfo) -> str | None:
    return moment.astimezone(tz).isoformat() if moment else None


def _name(names: dict[str, str], item: str | None) -> str | None:
    return names.get(str(item)) if item else None


def _trail(moves: dict[tuple, list[dict]], place: tuple, until: datetime, tz: ZoneInfo) -> list[dict]:
    """The movements at one item's location in the days before a count, oldest first, the latest kept.

    (100647 at A01B counted 13:01) -> [picked 1 at 00:54, moved in 36 at 08:33]
    """
    since = until - timedelta(days=TRAIL_DAYS)
    lines = [m for m in moves.get(place, []) if since <= m["at"] <= until]
    return [{"at": _iso(m["at"], tz), "what": m["what"], "quantity": m["quantity"], "lot": m["lot"], "ref": m["ref"]}
            for m in lines[-TRAIL_SHOWN:]]


def _movement_index(picks: list[dict], moves: list[dict], waste: list[dict],
                    receipts: list[dict]) -> dict[tuple, list[dict]]:
    """Every movement by the (warehouse, item, location) it touched, oldest first; the warehouse is
    in the key because two sites use the same location codes."""
    index: dict[tuple, list[dict]] = {}

    def add(row, location, what, quantity, lot, ref) -> None:
        item, at = row["item"], row["at"]
        value = ss.dec(quantity)
        if item and location and value is not None:
            index.setdefault((row["warehouse"], item, location), []).append(
                {"at": at, "what": what, "quantity": ss.plain(value), "lot": lot, "ref": ref})

    for p in picks:
        add(p, p["from_location"], "picked", p["quantity"], p["lot"], p["delivery"])
    for m in moves:
        add(m, m["Location"], "moved out", m["Quantity"], m["lot"], m["to_location"])
        add(m, m["to_location"], "moved in", m["Quantity"], m["lot"], m["Location"])
    for w in waste:
        add(w, w["Location"], "wasted", w["Quantity"], w["lot"], w["to_location"])
    for r in receipts:
        # in the purchase unit, named beside it, because it may not be the unit the balance is kept in
        add(r, r["Location"], "received", r["Quantity"], None, r["PurchaseOrderUoM"])
    for lines in index.values():
        lines.sort(key=lambda line: line["at"])
    return index


def _next_check(event: dict, name: str | None, item: str, location: str, tz: ZoneInfo) -> str:
    """The one physical check an exception asks for, in a sentence a supervisor can act on."""
    if event["group"] in ("shortage", "overage"):
        return stock_agent.recount_advice(name, location, item=item)
    if event["reason"] == "cleared_by_recount":
        return f"No action: the recount at {event['at'].astimezone(tz):%H:%M} agreed with the system."
    if event["reason"] == "wrong_lot":
        return f"Check the lot labels at {location}: the total agrees but the lots do not."
    # the handhelds never see an adjustment being made: the figures fit one, and that is all they say
    return ("After the movements since, the system balance is what this count would give. That is consistent with "
            "the count having been taken as the balance, not proof of it: confirm the adjustment in the WMS.")


def _count_groups(counts: list[dict], week_start: datetime, names: dict, units: dict, settings: dict,
                  moves: dict, tz: ZoneInfo) -> tuple[dict[str, list[dict]], list[dict], list[dict]]:
    """The count exceptions by group, worst first, the latest session of every place counted, and
    every pair of consecutive counts with whether the movements between them explain the change."""
    places: dict[tuple, list] = {}
    for c in counts:
        if c["item"] and c["Location"] and c["warehouse"]:
            places.setdefault((c["company"], c["warehouse"], c["item"], c["Location"]), []).append(
                (c["at"], c["InventoryNumber"] or "", c["LotNumber"] or c["lot"] or "", c["CountedQuantity"],
                 c["BalanceQuantity"], c["EmployeeName"] or c["user"]))
    groups: dict[str, list[dict]] = {"shortages": [], "overages": [], "recording_errors": [], "posted": []}
    latest_sessions = []
    pairs = []
    for (company, warehouse, item, location), lines in places.items():
        sessions = ss.place_sessions(lines)
        # Step 1: Only a place counted inside the window is on the page; the margin before it is
        # there to complete a session, not to bring older counts in
        if not sessions or sessions[-1]["at"] < week_start:
            continue
        latest_sessions.append({**sessions[-1], "location": location, "warehouse": warehouse})
        unit = units.get((company, str(item)))
        place = (warehouse, item, location)
        # counts are read COUNT_MARGIN_DAYS further back than movements, so week_start is where
        # the movements begin
        for pair in ss.tie_outs(sessions, moves.get(place, []), covered_from=week_start):
            pairs.append({
                "key": f"tie:{item}:{location}:{warehouse}:{pair['to_at'].isoformat()}", "item": item,
                "name": _name(names, item), "location": location, "site_id": warehouse, "unit": unit,
                "from_at": _iso(pair["from_at"], tz), "to_at": _iso(pair["to_at"], tz), "basis": pair["basis"],
                "counted_then": ss.plain(pair["counted_then"]), "moved": ss.plain(pair["moved"]),
                "expected": ss.plain(pair["expected"]), "system_now": ss.plain(pair["system_now"]),
                "unexplained": ss.plain(pair["unexplained"]), "is_tie": pair["is_tie"],
                "has_receipt": pair["has_receipt"],
                "trail": _trail(moves, place, pair["to_at"], tz),
                "next_check": "Ask what changed this balance away from a handheld: a desk adjustment, a transfer "
                              "or a count approval.",
            })
        # Step 2: Judge with the stock agent's rules in the item's unit, because a gap the Issues
        # page calls noise must not be an exception here
        rules = levels.rules_for(settings, warehouse, str(item), unit)

        def judged(counted: Decimal, balance: Decimal, unit=unit, rules=rules):
            return levels.judge_count(counted, balance, unit, rules)

        for event in ss.place_events(sessions, lambda c, b: judged(c, b).severity is not None,
                                     moves.get(place, []), week_start):
            verdict = judged(event["counted"], event["balance"])
            name = _name(names, item)
            row = {
                "key": f"{event['group']}:{item}:{location}:{warehouse}", "item": item, "name": name,
                "location": location, "site_id": warehouse, "unit": unit, "reason": event["reason"],
                "expected": ss.plain(event["balance"]), "counted": ss.plain(event["counted"]),
                "gap": ss.plain(event["gap"]), "size": levels.amount(abs(event["gap"]), unit),
                "level": verdict.severity, "level_reason": verdict.reason if verdict.severity else None,
                "at": _iso(event["at"], tz), "who": event["who"], "lots": event["lots"],
                "is_recounted": event["is_recounted"],
                "trail": _trail(moves, place, event["at"], tz),
                "next_check": _next_check(event, name, str(item), location, tz),
            }
            if event["reason"] == "cleared_by_recount":
                row |= {"first_counted": ss.plain(event["first_counted"]), "first_expected": ss.plain(event["first_balance"]),
                        "first_gap": ss.plain(event["first_gap"]), "first_at": _iso(event["first_at"], tz),
                        "minutes": event["minutes"]}
            if event["group"] == "posted":
                row["posted_by"] = _iso(event["posted_by"], tz)
            groups[GROUP_OF[event["group"]]].append(row)
    for rows in groups.values():
        rows.sort(key=lambda r: (SEVERITY_ORDER[r["level"]], -abs(Decimal(r["gap"]))))
    return groups, latest_sessions, pairs


def _investigate(pairs: list[dict], locations: list[dict], sessions: list[dict]) -> dict:
    """What deserves a closer look but is not an exception yet: count pairs the handheld movements do
    not explain, and locations a handheld looked at that nobody counted in the window.

    (1 pair of 1 unexplained by 6, Z09Z seen and not counted) -> tie_out 1 pair 0 ties, not_counted [Z09Z]
    """
    with_receipt = sum(1 for p in pairs if p["has_receipt"])
    open_pairs = sorted((p for p in pairs if not p["is_tie"] and not p["has_receipt"]),
                        key=lambda p: -abs(Decimal(p["unexplained"])))
    counted = {(s["warehouse"], s["location"]) for s in sessions}
    not_counted = [{"location": row["location"], "site_id": row["site_id"], "stock_zone": row["stock_zone"],
                    "items_seen": row["items_seen"], "last_seen_at": row["last_seen_at"]}
                   for row in locations if (row["site_id"], row["location"]) not in counted]
    return {
        "tie_out": {"pairs": len(pairs), "ties": len(pairs) - len(open_pairs) - with_receipt,
                    "with_receipt": with_receipt, "open": len(open_pairs), "rows": open_pairs[:INVESTIGATE_ROWS]},
        "not_counted": {"total": len(not_counted), "counted_locations": len(counted),
                        "rows": not_counted[:INVESTIGATE_ROWS]},
    }


def _waste_rows(waste: list[dict], names: dict, units: dict, tz: ZoneInfo) -> list[dict]:
    """Each recorded waste move, newest first; one sent to an ordinary location is flagged."""
    out = []
    for w in reversed(waste):
        quantity = ss.dec(w["Quantity"])
        if quantity is None:
            continue
        to_ordinary = (w["to_location"] or "").upper() != ss.WASTE_LOCATION
        out.append({
            "key": f"waste:{w['item']}:{w['lot']}:{w['at'].isoformat()}", "item": w["item"], "name": _name(names, w["item"]),
            "lot": w["lot"], "location": w["Location"], "to_location": w["to_location"], "site_id": w["warehouse"],
            "unit": units.get((w["company"], str(w["item"]))), "quantity": ss.plain(quantity),
            "at": _iso(w["at"], tz), "who": w["user"], "is_to_ordinary_location": to_ordinary,
            "next_check": (f"Ask why this went to {w['to_location']} through the waste screen." if to_ordinary
                           else "Recorded waste. No reason code is captured on the handheld."),
        })
    return out


def _late_rows(late: list[dict], tz: ZoneInfo) -> list[dict]:
    return [{"key": f"late:{p['site_id']}:{p['package']}", "package": p["package"], "site_id": p["site_id"],
             "delivery": p["delivery"], "staging": p["staging"],
             "lines": p["lines"], "hours": p["hours"], "at": _iso(p["at"], tz),
             "next_check": f"Find package {p['package']} for delivery {p['delivery']} in staging {p['staging']}; "
                           "load-scan it or report it missing."} for p in reversed(late)]


def _pick_dicts(picks: list[dict]) -> list[dict]:
    return [{"package": p["PackageNumber"] or "", "site_id": p["warehouse"], "delivery": p["delivery"], "at": p["at"],
             "staging": p["to_location"]} for p in picks]


def _loaded(scans: list[dict]) -> set[tuple]:
    """The packages a handheld load-scanned, each as its site and its number."""
    return {(r["warehouse"], r["PackageNumber"]) for r in scans if r["PackageNumber"]}


def _tiles(reads: dict[str, list[dict]], sessions: list[dict], since: datetime, units: dict, now: datetime) -> dict:
    """One window's tiles from the rows at or after its start; units are never added together."""
    def inside(rows: list[dict]) -> list[dict]:
        return [r for r in rows if r["at"] >= since]

    def unit_of(row: dict) -> str | None:
        return units.get((row["company"], str(row["item"])))

    picks, waste, received = inside(reads["ConfirmPickLine"]), inside(reads["StockMoveToWaste"]), inside(reads["ReceiptPO"])
    counted = [s for s in sessions if s["at"] >= since]
    loaded = _loaded(reads["LoadDeliveryPackage"])
    gaps = ss.load_gaps(_pick_dicts(picks), loaded, now, late_hours=LATE_LOAD_HOURS)
    short_lines = sum(1 for p in picks if (e := ss.dec(p["ExpectedQuantity"])) is not None
                      and p["quantity"] is not None and p["quantity"] < e)
    return {
        "counts": {"places": len(counted), "agree": sum(1 for s in counted if s["counted"] == s["balance"]),
                   "short": sum(1 for s in counted if s["counted"] < s["balance"]),
                   "over": sum(1 for s in counted if s["counted"] > s["balance"])},
        "picked": {"lines": len(picks), "short_lines": short_lines,
                   "units": ss.unit_totals((unit_of(p), p["quantity"]) for p in picks)},
        "packages": {k: gaps[k] for k in ("picked", "loaded", "not_loaded", "no_package_lines")},
        "waste": {"lines": len(waste), "units": ss.unit_totals((unit_of(w), w["Quantity"]) for w in waste)},
        "received": {"lines": len(received),
                     "units": ss.unit_totals(((r["PurchaseOrderUoM"] or "").upper() or None, r["Quantity"]) for r in received)},
        "moves": {"lines": len(inside(reads["StockMove"]))},
    }


def _locations(sightings: list[dict], names: dict, tz: ZoneInfo) -> list[dict]:
    """Where the system last said stock is: per location of each warehouse, the items a handheld
    looked at and when. Two sites use the same location codes, so a location is a warehouse's own."""
    latest: dict[tuple, dict] = {}
    for s in sightings:
        if s["item"] and s["Location"] and ss.dec(s["resp.QuantityOnHand"]) is not None:
            latest[(s["Location"], s["warehouse"], s["item"])] = s
    by_location: dict[tuple, list[dict]] = {}
    for (location, warehouse, _item), s in latest.items():
        by_location.setdefault((location, warehouse or ""), []).append(s)
    out = []
    for (location, warehouse), seen in sorted(by_location.items()):
        seen.sort(key=lambda s: s["at"], reverse=True)
        out.append({
            "location": location, "site_id": warehouse or None, "stock_zone": next((s["resp.StockZone"] for s in seen if s["resp.StockZone"]), None),
            "items_seen": len(seen), "last_seen_at": _iso(seen[0]["at"], tz), "oldest_seen_at": _iso(seen[-1]["at"], tz),
            "items": [{"item": s["item"], "name": _name(names, s["item"]),
                       "on_hand": ss.plain(ss.dec(s["resp.QuantityOnHand"])), "seen_at": _iso(s["at"], tz)}
                      for s in seen[:ITEMS_PER_LOCATION]],
        })
    return out


def _zones(locations: list[dict]) -> dict[tuple, str]:
    """The stock zone a handheld last saw at each warehouse's location.

    >>> _zones([{"site_id": "BRI", "location": "A01B", "stock_zone": "CH"}, {"site_id": "BRI", "location": "K03C", "stock_zone": None}])
    {('BRI', 'A01B'): 'CH'}
    """
    return {(row["site_id"], row["location"]): row["stock_zone"] for row in locations if row["stock_zone"]}


def _level_totals(queue: dict[str, list[dict]]) -> dict[str, dict[str, int]]:
    """How many rows of each count group are high, medium and low, counted before any cut.

    >>> _level_totals({"shortages": [{"level": "high"}, {"level": "low"}], "overages": [], "posted": []})["shortages"]
    {'high': 1, 'medium': 0, 'low': 1}
    """
    return {group: {level: sum(1 for row in queue[group] if row["level"] == level)
                    for level in ("high", "medium", "low")} for group in LEVELLED}


def panels(reads: dict[str, list[dict]], names: dict, units: dict, settings: dict, now: datetime, tz: ZoneInfo) -> dict:
    """Every panel of the page from the rows read: the windows' tiles, the exception groups and the
    locations.

    (the facts of 14 Dec for 100647 at A01B) -> queue.recording_errors holds it, queue.shortages does not
    """
    week_start = now - timedelta(days=WINDOW_DAYS)
    today_start = now.astimezone(tz).replace(hour=0, minute=0, second=0, microsecond=0)
    # Step 1: The movements by place, so each exception can show what happened before its count
    moves = _movement_index(reads["ConfirmPickLine"], reads["StockMove"], reads["StockMoveToWaste"],
                            reads["ReceiptPO"])
    # Step 2: The groups, each from its own facts, so a gap is in one group and counted once
    queue, sessions, pairs = _count_groups(reads["ReportCount"], week_start, names, units, settings, moves, tz)
    loaded = _loaded(reads["LoadDeliveryPackage"])
    gaps = ss.load_gaps(_pick_dicts(reads["ConfirmPickLine"]), loaded, now, late_hours=LATE_LOAD_HOURS)
    queue["waste"] = _waste_rows(reads["StockMoveToWaste"], names, units, tz)
    queue["late"] = _late_rows(gaps["late"], tz)
    locations = _locations(reads["GetSummarisedBalanceDetails"], names, tz)
    # Step 3: Name each row's zone, so the page can filter a list to one zone; a package has no
    # location and gets none
    # Only what a handheld saw at that warehouse names it: the harvested location lookup is keyed
    # by the code alone, so it would lend one site's zone to another site's location
    zones = _zones(locations)
    for row in [row for group in GROUPS for row in queue[group]] + pairs:
        if "location" in row:
            row["zone"] = zones.get((row["site_id"], row["location"]))
    return {
        "windows": {"today": {"start": _iso(today_start, tz), "tiles": _tiles(reads, sessions, today_start, units, now)},
                    "week": {"start": _iso(week_start, tz), "tiles": _tiles(reads, sessions, week_start, units, now)}},
        "queue_totals": {group: len(queue[group]) for group in GROUPS},
        "level_totals": _level_totals(queue),
        "queue": {group: queue[group][:LATE_ROWS if group == "late" else GROUP_ROWS] for group in GROUPS},
        "locations": locations[:LOCATION_ROWS], "locations_total": len(locations),
        "investigate": _investigate(pairs, locations, sessions),
    }


async def _fill(db: AsyncSession, customer_code: str, site: Site | None, start: datetime,
                end: datetime) -> dict | None:
    """The window's fill-rate report as row data; None where there is no pick settlement.

    (BRI, today) -> {"fill_rate": 0.9, "lines_in_full_rate": 0.5, ...} ; (no pick_release) -> None
    """
    try:
        report = await fill_rate.build(db, customer_code, start=start, end=end,
                                       site_id=site.site_id if site else None)
    except (UnknownSettlement, ReadProblem):
        return None
    return report.to_record()


# ============================================================== the row


def _size(row: dict) -> int:
    return len(json.dumps(row, default=str).encode())


def fit(row: dict, *, max_bytes: int = MAX_ROW_BYTES) -> dict:
    """The row as it is when it fits; else without the late packages past the first 100; else with
    every long list cut to 25 rows. What was cut is named, and the totals stay whole.

    >>> fit({"queue": {}, "locations": []}, max_bytes=100)
    {'queue': {}, 'locations': []}
    """
    if _size(row) <= max_bytes:
        return row
    # Step 1: The late list is the only one sent whole, so it gives way first, otherwise a busy
    # dispatch day would cost the page its shortages
    queue = row.get("queue", {})
    if len(queue.get("late", [])) > GROUP_ROWS:
        row["queue"] = {**queue, "late": queue["late"][:GROUP_ROWS]}
        row["trimmed"] = [f"late packages cut to {GROUP_ROWS} rows"]
        if _size(row) <= max_bytes:
            return row
    # Step 2: Still too big for the store: every long list is cut, because a row that cannot be
    # written shows nothing at all
    row["queue"] = {group: rows[:25] for group, rows in row.get("queue", {}).items()}
    row["locations"] = row.get("locations", [])[:25]
    for part in row.get("investigate", {}).values():
        part["rows"] = part["rows"][:25]
    row["trimmed"] = ["long lists cut to 25 rows"]
    return row


async def compute(db: AsyncSession, customer_code: str, site: Site | None = None, *, now: datetime | None = None) -> dict:
    """The Stock page's row for the whole customer or one site.

    (Site BRI) -> {"available": True, "windows": {...}, "queue": {...}, "locations": [...]}, its warehouse only ;
    (a site with no facts) -> the same shape, every group empty and cutoff None
    """
    # Step 1: The clock and the site, so "today" is the warehouse's day and a site sees its own rows
    tz = ZoneInfo(await get_customer_timezone(db, customer_code))
    now = (now or datetime.now(timezone.utc)).astimezone(tz)
    since = now - timedelta(days=WINDOW_DAYS)
    # Step 2: One bounded read per kind of fact; a read cut at its limit is named, because a
    # partial read would show packages as never loaded or a session as short of its lots
    reads: dict[str, list[dict]] = {}
    incomplete: list[str] = []
    for method in KEYS:
        start = since - timedelta(days=COUNT_MARGIN_DAYS) if method == "ReportCount" else since
        reads[method], is_complete = await _read(db, customer_code, method, start, site)
        if not is_complete:
            incomplete.append(method)
    # Step 3: The names, units and level settings the judgement needs, per company, because an
    # item number is a company's own
    items = {str(r["item"]) for rows in reads.values() for r in rows if r["item"]}
    names = await stock_agent.descriptions_of(db, customer_code, items, now)
    pairs = {(r["company"], str(r["item"])) for rows in reads.values() for r in rows if r["item"]}
    units = await stock_agent.units_of(db, customer_code, [{"company": c, "item": i} for c, i in pairs], now)
    settings = await _settings(db, customer_code)
    # Step 4: The arithmetic off the event loop, which also answers Teams questions
    built = await asyncio.to_thread(panels, reads, names, units, settings, now, tz)
    # Step 5: Each window's fill-rate report from the one shared builder, so this page and an
    # answer about the same window can never show two different fill rates
    for window in built["windows"].values():
        start = datetime.fromisoformat(window["start"])
        window["fill"] = await _fill(db, customer_code, site, start, now)
    moments = [rows[-1]["at"] for rows in reads.values() if rows]
    return fit({
        "available": True, "as_of": now.isoformat(), "cutoff": _iso(max(moments), tz) if moments else None,
        "site_id": site.site_id if site else ALL_SITES_ID, "scope": site.name if site else "all sites",
        "timezone": tz.key, "units_note": UNITS_NOTE, "late_load_hours": LATE_LOAD_HOURS,
        "capabilities": dict(CAPABILITIES), "incomplete": incomplete, **built,
    })


async def sweep_once(mirror: MirrorWriter, *, only: list[str] | None = None, tracker: ChangeTracker | None = None,
                     max_sites: int = 3, session_factory=None) -> list[str]:
    """Mirror the Stock page's rows (the whole customer and each active site) for every bound,
    enabled customer, or `only`; the codes written. One failure skips that customer. The page's
    drill-downs are not built here: they are optional, so they have a sweep and a loop of their own
    (stock_extra.sweep_once, chunk 353) and can hold back no page of any customer.

    (acme with sites BRI, LON) -> SITE#all#STOCK, SITE#BRI#STOCK, SITE#LON#STOCK ; (mirror down) -> []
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
                    # a site's row is read inside that site's own scope, never across companies
                    async with company_reader(db, code, site=site, session_factory=factory) as reader:
                        row = await compute(reader, code, site)
                        stamp = datetime.now(timezone.utc).timestamp()
                        await write_company_row(mirror, tracker, ROW_TYPE, code, site_id=row["site_id"],
                                                company=scoped_data.company_of(reader), payload=row,
                                                as_of=row["as_of"], now=stamp)
                written.append(code)
            except Exception:
                logger.exception("teams.stock_page_failed customer=%s", code)
                await db.rollback()
    return written
