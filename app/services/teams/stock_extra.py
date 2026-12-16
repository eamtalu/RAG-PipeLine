"""Two drill-downs for the Stock page (chunk 349), mirrored in a row of their own.

The Stock page's own row (stock_page.py) is close to the store's size limit, so what a supervisor
opens less often lives beside it as `site_stock_extra`, for the whole customer and for each site:

- repeat_short: items that keep coming up short. Counted short on REPEAT_COUNTS or more counts in
  REPEAT_DAYS days, judged with the same level rules as the page, and the items the stock agent
  already calls short on several releases (its `chronic_shorts`), so Issues and Stock agree.
- receipts: what came in during the last 7 days, by purchase order: the supplier's number, the lines,
  the quantities per purchase unit, and each receipt's lot, expiry and place.

Units only, as on the page. Ordered against received is not here: the handheld reads the ordered
quantity but the pipeline does not keep it (docs/stock/MAPPING-drilldowns.md in the edge repo).
"""

import asyncio
import logging
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

from sqlalchemy.ext.asyncio import AsyncSession

from app.persistence.repositories.customer_repository import get_customer_timezone
from app.services.advisories import levels
from app.services.advisories.agents import stock as stock_agent
from app.services import scoped_data
from app.services.teams import stock_page, stock_stats as ss
from app.services.teams.mirror import ChangeTracker, MirrorWriter, write_company_row
from app.services.teams.sites import ALL_SITES_ID, Site, company_reader, list_sites

logger = logging.getLogger(__name__)

ROW_TYPE = "site_stock_extra"
#: How far back counts are read for a repeat, and how many short counts make one (to confirm with the site).
REPEAT_DAYS = 30
REPEAT_COUNTS = 3
RECEIPT_DAYS = 7
ITEM_ROWS = 50
ORDER_ROWS = 60
LINES_PER_ORDER = 10
#: What the WMS said when it refused a receipt, kept this short so one message cannot fill the row.
REFUSAL_CHARS = 200
#: How long one drill-down row may take before it is given up for this pass (live Brighton: 4.5 s).
EXTRA_SECONDS = 45.0
#: How often the drill-downs are rebuilt, how long an unchanged row may be left unwritten, and how
#: long a stored row may be trusted (chunk 353). The three belong together: a healthy row is written
#: again within SKIP_SECONDS plus one pass, so a row older than FRESH_SECONDS was not replaced by
#: three passes in a row, and the edge hides it. The row carries FRESH_SECONDS itself.
PASS_SECONDS = 300.0
SKIP_SECONDS = 1800.0
FRESH_SECONDS = int(SKIP_SECONDS + 3 * PASS_SECONDS)
#: What every writer of a drill-down row last stored, so "unchanged" is judged against the store.
#: One memory for all of them (the scheduled pass, a switch's build): with one each, a pass would
#: skip figures equal to its own last write although another writer had since stored the row that
#: says "not available". The consumer is one process, so memory is the right place.
_writes = ChangeTracker(max_age_seconds=SKIP_SECONDS)


_last_stamp = 0


def _next_stamp() -> int:
    """A number for one build of one row, larger than every one given before: the clock in
    microseconds, or one more than the last when the clock has not moved (or went back). Two
    builds started in the same instant are still told apart, and the later one wins in the store.

    >>> first = _next_stamp(); _next_stamp() > first
    True
    """
    global _last_stamp
    _last_stamp = max(int(datetime.now(timezone.utc).timestamp() * 1_000_000), _last_stamp + 1)
    return _last_stamp


def forget_writes() -> None:
    """Forget what was stored, as after a restart (tests, which each start with an empty store)."""
    global _writes
    _writes = ChangeTracker(max_age_seconds=SKIP_SECONDS)
RECEIPT_KEYS = ("OrderNumber", "OrderLine", "SupplierNumber", "Quantity", "PurchaseOrderUoM", "LotNumber", "ExpiryDate",
                "Location", "EmployeeName")


def count_history(counts: list[dict], is_short: Callable[..., bool]) -> list[dict]:
    """How often each item of a warehouse was counted and found short, whether or not that makes it
    a repeat. A count is one count number at one location; a recount inside it is the same count.

    (item 900 short on 1 of its 2 counts) -> one row, times_short 1, times_counted 2
    """
    # Step 1: The counts of each place, as the page builds them, so a recount is never a second count
    places: dict[tuple, list] = {}
    for c in counts:
        if c["item"] and c["Location"] and c["warehouse"]:
            places.setdefault((c["company"], c["warehouse"], c["item"], c["Location"]), []).append(
                (c["at"], c["InventoryNumber"] or "", c["LotNumber"] or c["lot"] or "", c["CountedQuantity"],
                 c["BalanceQuantity"], c["EmployeeName"] or c["user"]))
    # Step 2: Add up per item of a warehouse, because the same item is short at one site and fine at another
    items: dict[tuple, dict] = {}
    for (company, warehouse, item, location), lines in places.items():
        entry = items.setdefault((company, warehouse, item), {
            "company": company, "site_id": warehouse, "item": item, "times_short": 0, "times_counted": 0,
            "places": set(), "last_short_at": None, "latest_gap": None})
        for session in ss.place_sessions(lines):
            entry["times_counted"] += 1
            gap = session["counted"] - session["balance"]
            if gap < 0 and is_short(session["counted"], session["balance"], company=company, warehouse=warehouse, item=item):
                entry["times_short"] += 1
                entry["places"].add(location)
                if entry["last_short_at"] is None or session["at"] > entry["last_short_at"]:
                    entry["last_short_at"], entry["latest_gap"] = session["at"], ss.plain(gap)
    return [{**entry, "places": sorted(entry["places"])} for entry in items.values()]


def repeat_shorts(counts: list[dict], is_short: Callable[..., bool]) -> list[dict]:
    """The items counted short on REPEAT_COUNTS or more counts, per warehouse, most often first.

    (item 900 short on 3 of its 4 counts) -> one row, times_short 3, times_counted 4 ;
    (short twice at BRI and twice at LON) -> nothing: a warehouse's counts are its own
    """
    repeats = [entry for entry in count_history(counts, is_short) if entry["times_short"] >= REPEAT_COUNTS]
    return sorted(repeats, key=lambda r: (-r["times_short"], -r["last_short_at"].timestamp(), r["item"]))


def _short_text(text: str | None) -> str | None:
    """A message cut to REFUSAL_CHARS, with a mark when it was longer; None when there is none.

    >>> _short_text("Status proposal 2 is invalid"), _short_text(None), len(_short_text("E" * 500))
    ('Status proposal 2 is invalid', None, 201)
    """
    if not text:
        return None
    return text if len(text) <= REFUSAL_CHARS else text[:REFUSAL_CHARS] + "…"


def receipts_by_order(receipts: list[dict], names: dict[str, str], refused: list[dict] | None = None) -> list[dict]:
    """Receipts grouped by purchase order of a warehouse, the newest activity first; each with its
    newest LINES_PER_ORDER receipts. A receipt the WMS refused is listed too, marked with what the
    WMS said, and an order whose receipts were all refused is still an order: otherwise a refusal
    could be counted and never found. Quantities are in the purchase unit, the accepted ones only,
    and never added across units.

    (order 4500001: 5 CS, 2.5 KG, 1 CS) -> lines 2, receipts 3, units {"CS": "6", "KG": "2.5"} ;
    (order 4500007: one receipt, refused) -> receipts 0, refused 1, its line marked is_refused
    """
    orders: dict[tuple, dict] = {}
    for r in [*receipts, *({**x, "is_refused": True} for x in refused or [])]:
        if not r["OrderNumber"]:
            continue
        order = orders.setdefault((r["warehouse"], r["OrderNumber"]), {
            "key": f"po:{r['warehouse']}:{r['OrderNumber']}", "order": r["OrderNumber"], "site_id": r["warehouse"],
            "supplier": None, "first_at": r["at"], "last_at": r["at"], "all": []})
        order["supplier"] = order["supplier"] or r["SupplierNumber"] or None
        order["first_at"], order["last_at"] = min(order["first_at"], r["at"]), max(order["last_at"], r["at"])
        order["all"].append(r)
    out = []
    for order in orders.values():
        every = sorted(order.pop("all"), key=lambda r: r["at"], reverse=True)
        accepted = [r for r in every if not r.get("is_refused")]
        out.append({
            **order, "lines": len({r["OrderLine"] for r in every}), "receipts": len(accepted),
            "refused": len(every) - len(accepted),
            "units": ss.unit_totals(((r["PurchaseOrderUoM"] or "").upper() or None, r["Quantity"]) for r in accepted),
            "rows": [{"line": r["OrderLine"], "item": r["item"], "name": names.get(str(r["item"])) if r["item"] else None,
                      "quantity": ss.plain(ss.dec(r["Quantity"]) or Decimal(0)), "uom": (r["PurchaseOrderUoM"] or "").upper() or None,
                      "lot": r["LotNumber"] or None, "expiry": r["ExpiryDate"] or None, "location": r["Location"] or None,
                      "at": r["at"], "who": r["EmployeeName"] or r["user"], "is_refused": bool(r.get("is_refused")),
                      "refusal": _short_text(r.get("resp.ErrorMessage")) if r.get("is_refused") else None}
                     for r in every[:LINES_PER_ORDER]]})
    return sorted(out, key=lambda o: o["last_at"], reverse=True)


def merged(history: list[dict], picked: list[dict], names: dict, units: dict) -> list[dict]:
    """One row per item of a warehouse that is a repeat by its counts or by its releases, the most
    repeated first. An item listed for its releases keeps its own count history, so its row never
    says it was counted 0 times when it was counted.

    (item 900 short on 3 counts, item 901 short on 4 releases and on 1 of its 2 counts) -> 901 with
    times_short 1 of 2, then 900 ; (short on 1 count, never on a release) -> not listed
    """
    counted = {(c["site_id"], c["item"]): c for c in history}
    rows: dict[tuple, dict] = {key: {**c, "picked": None} for key, c in counted.items() if c["times_short"] >= REPEAT_COUNTS}
    for p in picked:
        key = (p["warehouse"], p["item"])
        row = rows.setdefault(key, {**counted[key], "picked": None} if key in counted else {
            "company": p["company"], "site_id": p["warehouse"], "item": p["item"], "times_short": 0, "times_counted": 0,
            "places": [], "last_short_at": None, "latest_gap": None})
        row["picked"] = {"releases": p["releases"], "units_short": ss.plain(p["units_short"])}
    out = []
    for row in rows.values():
        out.append({**row, "key": f"repeat:{row['site_id']}:{row['item']}", "name": names.get(str(row["item"])),
                    "unit": units.get((row["company"], str(row["item"])))})
    return sorted(out, key=lambda r: (-(r["times_short"] + (r["picked"] or {}).get("releases", 0)), r["item"]))


#: What a row over the store's limit is cut to, step by step, until it fits.
_CUTS = ((30, 5, 25), (15, 3, 15), (5, 1, 5))


def fit(row: dict, *, max_bytes: int = stock_page.MAX_ROW_BYTES) -> dict:
    """The row as it is when it fits the store; else with fewer orders, fewer lines per order and
    fewer repeat items, saying so. The totals stay whole, so the page still says how many there are.

    (60 long orders over the limit) -> 30 orders of 5 lines, trimmed named ; (a small row) -> itself
    """
    for orders, lines, repeats in _CUTS:
        if stock_page._size(row) <= max_bytes:
            return row
        row["receipts"]["rows"] = [{**order, "rows": order["rows"][:lines]} for order in row["receipts"]["rows"][:orders]]
        row["repeat_short"]["rows"] = row["repeat_short"]["rows"][:repeats]
        row["trimmed"] = [f"lists cut to {orders} orders of {lines} receipts and {repeats} items"]
    # the last resort: a row the store would refuse shows nothing at all, so the lists go and the
    # totals stay, and the page says why
    if stock_page._size(row) > max_bytes:
        row["receipts"]["rows"], row["repeat_short"]["rows"] = [], []
        row["trimmed"] = ["lists left out: too large for the page"]
    return row


async def compute(db: AsyncSession, customer_code: str, site: Site | None = None, *, now: datetime | None = None) -> dict:
    """The drill-down row for the whole customer or one site.

    (Site BRI) -> {"repeat_short": {...}, "receipts": {...}}, its warehouse only ; (no facts) -> both empty
    """
    # Step 1: The clock and the reads, each bounded; a cut read is named so a short list is not
    # taken for a quiet site
    tz = ZoneInfo(await get_customer_timezone(db, customer_code))
    now = (now or datetime.now(timezone.utc)).astimezone(tz)
    incomplete: list[str] = []
    counts, is_whole = await stock_page._read(db, customer_code, "ReportCount", now - timedelta(days=REPEAT_DAYS), site)
    if not is_whole:
        incomplete.append("ReportCount")
    since = now - timedelta(days=RECEIPT_DAYS)
    receipts, is_whole = await stock_page._read(db, customer_code, "ReceiptPO", since, site, keys=RECEIPT_KEYS)
    refused, is_refused_whole = await stock_page._read(db, customer_code, "ReceiptPO", since, site,
                                        keys=(*RECEIPT_KEYS, "resp.ErrorMessage"), is_accepted=False)
    if not is_whole:
        incomplete.append("ReceiptPO")
    if not is_refused_whole:
        incomplete.append("ReceiptPO (refused)")
    # Step 2: The names, units and level settings, so a count is judged short exactly as the page judges it
    items = {str(r["item"]) for r in counts + receipts if r["item"]}
    names = await stock_agent.descriptions_of(db, customer_code, items, now)
    pairs = {(r["company"], str(r["item"])) for r in counts if r["item"]}
    units = await stock_agent.units_of(db, customer_code, [{"company": c, "item": i} for c, i in pairs], now)
    settings = await stock_page._settings(db, customer_code)

    def is_short(counted: Decimal, balance: Decimal, *, company: str, warehouse: str, item: str) -> bool:
        unit = units.get((company, str(item)))
        return levels.judge_count(counted, balance, unit, levels.rules_for(settings, warehouse, str(item), unit)).severity is not None

    # Step 3: The items the stock agent already calls short on several releases, so the two pages agree
    picked = await stock_agent.chronic_shorts(db, customer_code, now, min_releases=stock_agent._fewest_releases(settings))
    if not picked.is_complete:
        incomplete.append("releases")
    picked_rows = [p for p in picked.rows if p["warehouse"] and (site is None or p["warehouse"] == site.site_id)]
    # Step 4: The arithmetic off the event loop, then the moments as text in the customer's own clock
    history = await asyncio.to_thread(count_history, counts, is_short)
    orders = await asyncio.to_thread(receipts_by_order, receipts, names, refused)
    repeats = merged(history, picked_rows, names, units)
    iso = stock_page._iso
    for repeat in repeats:
        repeat["last_short_at"] = iso(repeat["last_short_at"], tz)
    for order in orders:
        order["first_at"], order["last_at"] = iso(order["first_at"], tz), iso(order["last_at"], tz)
        for line in order["rows"]:
            line["at"] = iso(line["at"], tz)
    return fit({
        "available": True, "as_of": now.isoformat(), "site_id": site.site_id if site else ALL_SITES_ID,
        "repeat_days": REPEAT_DAYS, "repeat_counts": REPEAT_COUNTS, "receipt_days": RECEIPT_DAYS, "incomplete": incomplete,
        "repeat_short": {"total": len(repeats), "rows": repeats[:ITEM_ROWS]},
        "receipts": {"total": len(orders), "receipts_total": len(receipts), "refused_total": len(refused),
                     "no_order": sum(1 for r in receipts if not r["OrderNumber"]), "rows": orders[:ORDER_ROWS]},
    })


def unavailable(site: Site | None, now: datetime, note: str) -> dict:
    """The row that says the drill-downs could not be built this pass. It replaces the row of an
    earlier pass, so old drill-downs are never left in the store looking current.

    (Site BRI, "timed out") -> {"available": False, "site_id": "BRI", "note": "timed out", ...}
    """
    return {"available": False, "as_of": now.isoformat(), "site_id": site.site_id if site else ALL_SITES_ID, "note": note}


async def compute_or_unavailable(db: AsyncSession, customer_code: str, site: Site | None = None) -> dict:
    """The drill-down row, or the row that says it could not be built: it never raises and never
    takes longer than EXTRA_SECONDS, because the drill-downs are optional and the Stock page is not.

    (a healthy read) -> the row ; (a failed or stalled read) -> unavailable(...), the failure logged
    """
    try:
        return await asyncio.wait_for(compute(db, customer_code, site), EXTRA_SECONDS)
    except Exception as error:
        logger.exception("teams.stock_extra_failed customer=%s site=%s", customer_code, site.site_id if site else ALL_SITES_ID)
        # Step 1: Leave the session usable for whatever the caller reads next
        try:
            await db.rollback()
        except Exception:
            logger.warning("teams.stock_extra_rollback_failed customer=%s", customer_code, exc_info=True)
        note = "the drill-downs took too long" if isinstance(error, asyncio.TimeoutError) else "the drill-downs could not be read"
        return unavailable(site, datetime.now(timezone.utc), note)


async def write_row(mirror: MirrorWriter, reader, customer_code: str, site: Site | None, *,
                    company: str | None, with_plain: bool = True) -> bool:
    """Build and store one drill-down row; whether the store now holds this pass's row. It never
    raises: a failed or stalled read is stored as the row that says so, and when the store takes
    neither, the row of an earlier pass is left to run out, because every row says how long it may
    be trusted. An unchanged row is left alone for SKIP_SECONDS, judged by the one shared memory,
    and a row is never written over one whose build started later.

    (healthy) -> the row, True ; (the read fails) -> available: false, True ; (the store refuses both) -> False
    """
    # Step 1: Stamp the row as this build starts, before anything is read. The store takes a row
    # only over an older stamp of another build (DynamoDB checks it itself), and the shared memory
    # drops a row once a later build has settled, so a build that started earlier, however late its
    # write lands or its read fails, cannot replace what a later build stored or left unchanged
    stamp = _next_stamp()
    extra = await compute_or_unavailable(reader, customer_code, site)
    # Step 2: The row, or failing that the small row that says the drill-downs are not available
    for payload in (extra, unavailable(site, datetime.now(timezone.utc), "the drill-downs could not be stored")):
        try:
            await write_company_row(mirror, _writes, ROW_TYPE, customer_code, site_id=payload["site_id"],
                                    company=company, payload={**payload, "fresh_for_seconds": FRESH_SECONDS},
                                    as_of=payload["as_of"], now=datetime.now(timezone.utc).timestamp(),
                                    with_plain=with_plain, source_version=stamp)
            return True
        except Exception:
            logger.exception("teams.stock_extra_write_failed customer=%s site=%s", customer_code, payload["site_id"])
    return False


async def sweep_once(mirror: MirrorWriter, *, only: list[str] | None = None, max_sites: int = 3,
                     session_factory=None) -> list[str]:
    """Mirror the Stock page's drill-down rows (the whole customer and each active site) for every
    bound, enabled customer, or `only`; the codes done. Apart from the Stock page's own sweep, so
    no drill-down, however slow, is ever ahead of a page.

    (acme with sites BRI, LON) -> SITE#all#STOCKEXTRA, SITE#BRI#STOCKEXTRA, SITE#LON#STOCKEXTRA
    """
    from app.config.database import async_session
    from app.persistence.repositories.teams_repository import TeamsBindingRepository

    factory = session_factory or async_session
    done: list[str] = []
    async with factory() as db:
        codes = list(only) if only is not None else sorted(
            {b.customer_code for b in await TeamsBindingRepository(db).list_all() if b.enabled})
        for code in codes:
            try:
                for site in [None, *(await list_sites(db, code))[:max_sites]]:
                    # a site's row is read inside that site's own scope, never across companies
                    async with company_reader(db, code, site=site, session_factory=factory) as reader:
                        await write_row(mirror, reader, code, site, company=scoped_data.company_of(reader))
                done.append(code)
            except Exception:
                logger.exception("teams.stock_extra_sweep_failed customer=%s", code)
                await db.rollback()
    return done
