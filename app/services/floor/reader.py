"""The reads behind the Floor page (chunk 426), through a session limited to one company and site."""

from __future__ import annotations

from collections.abc import Collection, Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.persistence.models.analytics_at_risk import AnalyticsAtRiskDelivery
from app.persistence.models.analytics_fact import AnalyticsFact
from app.persistence.models.log_entry import LogEntry
from app.persistence.models.log_entry_assignment import LogEntryAssignment
from app.persistence.models.log_transaction import LogTransaction
from app.services.floor.night import Night
from app.services.floor.order_lines import ListLine
from app.services.floor.scans import Scan, amount, delivery_of
from app.services.floor.stock_ledger import Balance

KINDS = {"ConfirmPickLine": "pick", "ReportCount": "count", "StockMove": "move", "StockMoveToWaste": "waste",
         "ReceiptPO": "receipt", "LoadDeliveryPackage": "load"}
#: The handheld call behind each answer of the WMS that is read here.
ANSWERS = {"SelPickDetail": "ListPickLinesByUser", "LstSumQty": "GetSummarisedBalanceDetails",
           "LstItmAltUnitMs": "ListItemAlternateUnitsOfMeasure"}
ATTRIBUTES = ("Location", "Quantity", "ExpectedQuantity", "CountedQuantity", "BalanceQuantity", "PackageNumber",
              "PurchaseOrderUoM", "EmployeeName", "resp.ErrorMessage")
#: The lines of one call are written within this time of its start.
ONE_CALL = timedelta(minutes=5)


@dataclass(frozen=True, slots=True)
class CaseSize:
    """How many single units one unit of an item holds."""

    at: int
    item: str
    unit: str
    factor: float


Answer = ListLine | Balance | CaseSize


async def read_scans(db: AsyncSession, customer_code: str, warehouses: Collection[str], since: datetime, until: datetime) -> list[Scan]:
    """Every handheld scan of the site in the period, oldest first; scans of one moment in the order
    their calls started, so that two reads of the same scans never differ (chunk 430).

    (a pick, a refused move) -> [Scan(kind="pick", ...), Scan(kind="fail", what="StockMove", ...)]
    """
    f = AnalyticsFact
    rows = await db.execute(
        select(f.event_time, f.method, f.status, f.quantity_classification, f.from_location, f.to_location,
               f.item_number, f.quantity, f.delivery_number, f.user_name,
               *(f.attributes[key].astext.label(key) for key in ATTRIBUTES))
        .where(f.customer_code == customer_code, f.warehouse.in_(warehouses), f.method.in_(KINDS),
               f.event_time >= since, f.event_time < until)
        .order_by(f.event_time, f.source_started_at, f.source_transaction_id))
    return [scan for row in rows.mappings() if (scan := scan_of(row)) is not None]


def _load(row, about: dict) -> Scan:
    box = row["PackageNumber"] or None
    return Scan(kind="load", box=box, delivery=delivery_of(box), **about)


def _count(row, about: dict) -> Scan:
    return Scan(kind="count", place=row["Location"], qty=amount(row["CountedQuantity"]),
                system=amount(row["BalanceQuantity"]), **about)


def _receipt(row, about: dict) -> Scan:
    return Scan(kind="receipt", place=row["Location"], qty=amount(row["Quantity"]), unit=row["PurchaseOrderUoM"], **about)


def _move(row, about: dict) -> Scan:
    return Scan(kind=KINDS[row["method"]], place=row["Location"], to=row["to_location"] or None,
                qty=amount(row["Quantity"]), **about)


def _pick(row, about: dict) -> Scan | None:
    """A confirmation is a pick, or a try that took nothing; the analytics already decided which."""
    order = {"place": _place_of(row), "lane": row["to_location"] or None, "delivery": row["delivery_number"] or None}
    if row["quantity_classification"] == "pick":
        return Scan(kind="pick", qty=amount(row["quantity"]), box=row["PackageNumber"] or None, **order, **about)
    if row["quantity_classification"] == "attempt":
        return Scan(kind="empty", qty=amount(row["ExpectedQuantity"]), **order, **about)
    return None


#: How each call is read; the names are those of the handheld's own calls.
_BUILDERS = {"ConfirmPickLine": _pick, "ReportCount": _count, "StockMove": _move, "StockMoveToWaste": _move,
             "ReceiptPO": _receipt, "LoadDeliveryPackage": _load}


def _place_of(row) -> str | None:
    return row["from_location"] or row["Location"] or None


def scan_of(row) -> Scan | None:
    """One stored call as a scan, or None for a pick confirmation that says neither what was taken
    nor that nothing was.

    (ConfirmPickLine, success, pick) -> Scan(kind="pick") ; (the same, attempt) -> Scan(kind="empty") ;
    (any, not success) -> Scan(kind="fail", what=<the call>, reason=<the answer>)
    """
    about = {"at": int(row["event_time"].timestamp()), "item": row["item_number"] or None,
             "who": row["user_name"] or None, "name": row["EmployeeName"] or None}
    # Step 1: A refused call moved nothing, so it must not count as what it tried to be
    if row["status"] != "success":
        return Scan(kind="fail", place=_place_of(row), what=row["method"], reason=row["resp.ErrorMessage"] or None, **about)
    return _BUILDERS[row["method"]](row, about)


async def read_answers(db: AsyncSession, customer_code: str, warehouses: Collection[str], since: datetime, until: datetime) -> list[Answer]:
    """What the WMS answered in the period about pick lists, balances and case sizes, in the order
    of the log: the stock of a place is the last balance shown, so two balances of one second
    must come in the same order every time (chunk 430).

    (a pick list opened, a balance shown) -> [ListLine(...), Balance(...)] ;
    (two balances of one second, lines 7 and 8 of a log) -> line 7's, then line 8's
    """
    entry, link, call = LogEntry, LogEntryAssignment, LogTransaction
    # Step 1: Bound all three tables by time, otherwise each read opens every daily partition
    late = until + ONE_CALL
    rows = await db.execute(
        select(entry.timestamp, entry.mi_transaction, entry.fields["records"], call.item_number)
        .select_from(call)
        .join(link, link.transaction_id == call.id)
        .join(entry, and_(entry.id == link.entry_id, entry.timestamp == link.entry_ts))
        .where(call.customer_code == customer_code, call.warehouse.in_(warehouses), call.method.in_(ANSWERS.values()),
               call.started_at >= since - ONE_CALL, call.started_at < until,
               link.entry_ts >= since, link.entry_ts < late,
               # Step 2: The period is that of the line itself, so two periods in a row share no line
               entry.timestamp >= since, entry.timestamp < until,
               entry.mi_transaction.in_(ANSWERS), entry.record_count > 0)
        # Step 3: The order of the log itself, and the line's own id where two logs share a moment
        .order_by(entry.timestamp, entry.source_file, entry.line_number, entry.id))
    return [answer for at, answered, records, item in rows for record in records or []
            if (answer := answer_of(int(at.timestamp()), answered, record, item)) is not None]


def _balance(at: int, record: dict, _item: str | None) -> Balance | None:
    stock = amount(record.get("STQT"))
    if stock is None or not record.get("ITNO") or not record.get("WHSL"):
        return None
    return Balance(at, record["ITNO"], record["WHSL"], stock)


def _case_size(at: int, record: dict, item: str | None) -> CaseSize | None:
    factor = amount(record.get("COFA"))
    return CaseSize(at, item, record["ALUN"], factor) if item and record.get("ALUN") and factor else None


def _list_line(at: int, record: dict, _item: str | None) -> ListLine | None:
    wanted = amount(record.get("TRQT"))
    if not wanted or not record.get("ITNO") or not record.get("RIDI"):
        return None
    text = {key: record.get(key) or "" for key in ("PLSX", "RIDN", "RIDL", "RIDX", "STAT", "WHSL")}
    return ListLine(at=at, delivery=record["RIDI"], list_no=text["PLSX"], item=record["ITNO"], wanted=wanted,
                    order_line=(text["RIDN"], text["RIDL"], text["RIDX"]), state=text["STAT"], place=text["WHSL"],
                    unit=record.get("UNMS") or None)


_ANSWER_BUILDERS = {"LstSumQty": _balance, "LstItmAltUnitMs": _case_size, "SelPickDetail": _list_line}


def answer_of(at: int, answered: str, record: dict, item: str | None) -> Answer | None:
    """One record of an answer, or None when it lacks what makes it useful.

    >>> answer_of(5, "LstSumQty", {"ITNO": "10", "WHSL": "A01A", "STQT": "8.000"}, None)
    Balance(at=5, item='10', place='A01A', stock=8)
    >>> answer_of(5, "LstItmAltUnitMs", {"ALUN": "CS", "COFA": "12"}, "10")
    CaseSize(at=5, item='10', unit='CS', factor=12)
    >>> answer_of(5, "LstSumQty", {"ITNO": "10"}, None) is None
    True
    """
    return _ANSWER_BUILDERS[answered](at, record, item)


async def read_deliveries(db: AsyncSession, customer_code: str, warehouses: Collection[str], night: Night,
                          numbers: Iterable[str]) -> list[AnalyticsAtRiskDelivery]:
    """What is known of these deliveries, and of the ones that leave in the night and were ever at
    risk: a delivery nobody started is the one most likely to be late.

    (["90001"]) -> every departure of 90001 ; ([], 90002 at risk and leaving at 05:00) -> 90002
    """
    d = AnalyticsAtRiskDelivery
    leaves = [datetime.fromtimestamp(at, timezone.utc) for at in (night.start, night.end)]
    rows = await db.scalars(select(d).where(
        d.customer_code == customer_code, d.warehouse.in_(warehouses),
        or_(d.delivery_number.in_(sorted(set(numbers))), and_(d.departure_at > leaves[0], d.departure_at <= leaves[1])))
        .order_by(d.departure_date))
    wanted = set(numbers)
    return [row for row in rows if row.tier_history or row.delivery_number in wanted]
