"""The Releases page's delivery and customer tables over every line of a window (chunk 420).

The page lists at most 40,000 of a window's newest lines for its feed and charts. Its delivery and
customer tables are built here instead, from grouped reads of every line, so a busy week never
shows a sample of its newest lines as the week's figures, and a delivery or customer with only
older lines never drops out.

Three grouped reads per window, in the page's one read-only snapshot with its data scope, after
the fill-rate definition is checked: every line by delivery and short flag; the zero-picks; and
the over-picks. A line whose expected quantity never arrived is "unassessed": counted, never called
complete or short (review of chunk 420). Each line is labelled with its item's unit and its delivery's customer as they were
when the line was picked, so a delivery that moved from Hotel A to Hotel B mid-week keeps each
line under the customer it was picked for. The figures follow the fill-rate builder: a line whose
expected quantity never arrived is in neither fill rate nor shortages, and a line picked over its
order counts as in full.

Example: delivery 27907 of Hotel Grand has bread 10 ordered 8 picked on Monday and milk 10
ordered 10 picked on Friday. Its row reads 2 lines, 1 short, 0 zero-picks, 1 partial, short 2 EA,
fill rate 90%, whatever the page listed.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from app.services.analytics import item_units, settle_reads
from app.services.report_builders import fill_rate as fill_rate_builder

SETTLEMENT = fill_rate_builder.SETTLEMENT
#: the lookup and attribute that name a delivery's customer (the listed rows' delivery.customer_name)
CUSTOMER = ("delivery", "customer_name", "delivery_number")
#: the settled value holding a line's last confirmation, where the settlement keeps one
LATEST = "finished_at"


@dataclass(frozen=True)
class WindowTables:
    """One window's delivery and customer rows and its totals, over every line of it."""

    deliveries: list[dict]
    customers: list[dict]
    #: the whole window: lines, and how they ended (exact, over, zeroPick, partial, unassessed)
    totals: dict


async def window_tables(snapshot, customer_code: str, *, start: datetime, end: datetime,
                        where: list[str], customer: str | None = None) -> WindowTables | None:
    """The delivery and customer rows and the totals of [start, end) over every line, read in
    the page's snapshot (`fill_rate.snapshot_like`), or None when the settlement's rules are not
    the approved ones (the page then withholds its figures).

    (BRI this week) -> WindowTables(deliveries=[{delivery 27907, lines 2, ...}], customers=[...],
    totals={lines 2, ...})
    """
    try:
        # Step 1: Check the rules first, because every count below trusts the short flag.
        row, settlement = await settle_reads.declared(snapshot, customer_code, SETTLEMENT)
        fill_rate_builder.check_definition(row.definition or {})
    except fill_rate_builder.DefinitionChanged:
        return None
    # Step 2: Every line, the zero-picks and the over-picks, grouped by delivery with the unit
    # and the customer each line had when it was picked, and its latest finish time.
    latest = LATEST if LATEST in {v.name for v in settlement.values} else None
    every = await _read(snapshot, customer_code, start, end, where, latest)
    zeros = await _read(snapshot, customer_code, start, end, [*where, "is_short==1", "picked==0"],
                        latest)
    overs = await _read(snapshot, customer_code, start, end, [*where, "is_short==0", "shortfall>0"],
                        latest)
    if customer is not None:
        # a customer filter keeps the lines picked for that customer, as at each line's own time
        every, zeros, overs = ([g for g in groups if g["also"].get("customer") == customer]
                               for groups in (every, zeros, overs))
    # Step 3: Add the groups up per delivery, per customer and for the whole window, by the
    # builder's one formula.
    deliveries = _rows_by(every, zeros, overs, key=lambda g: g["dimensions"][0], start=start,
                          end=end)
    customers = _rows_by(every, zeros, overs, key=lambda g: g["also"]["customer"], start=start,
                         end=end)
    for delivery, figures in deliveries.items():
        figures["delivery"] = delivery
        figures["customer"] = figures.pop("shortCustomer") if figures["shortLines"] else \
            figures["customer"]
    for customer, figures in customers.items():
        figures["customer"] = customer
    totals = _rows_by(every, zeros, overs, key=lambda g: "all", start=start, end=end).get(
        "all", {"lines": 0, "shortLines": 0, "zeroPicks": 0, "partials": 0, "over": 0,
                "unassessed": 0, "exact": 0, "unitsShort": {}, "fillRate": None})
    return WindowTables(deliveries=list(deliveries.values()), customers=list(customers.values()),
                        totals=totals)


async def short_by_item(snapshot, customer_code: str, *, start: datetime, end: datetime,
                        where: list[str]) -> dict[str, dict[str, float]] | None:
    """Units short per item and per unit kind, over short lines only and with each line's unit as
    at its own time, read in the page's snapshot, for the chronic-items table; None when the
    rules were refused.

    (last 7 days at BRI) -> {"104568": {"KG": 3.5}, "200110": {"EA": 12.0}}
    """
    try:
        row, _settlement = await settle_reads.declared(snapshot, customer_code, SETTLEMENT)
        fill_rate_builder.check_definition(row.definition or {})
    except fill_rate_builder.DefinitionChanged:
        return None
    read = await settle_reads.grouped_at(
        snapshot, customer_code, SETTLEMENT, group_by=["item_number"],
        lookup=item_units.DESCRIPTION_LOOKUP, attribute=item_units.UNIT_ATTRIBUTE,
        key_field="item_number", start=start, end=end, where=[*where, "is_short==1"])
    out: dict[str, dict[str, float]] = {}
    for group in read.get("rows") or []:
        unit = fill_rate_builder.unit_name(group["attribute"])
        totals = out.setdefault(str(group["dimensions"][0]), {})
        totals[unit] = totals.get(unit, 0.0) - float(group.get("shortfall") or 0)
    return out


async def _read(db, customer_code: str, start: datetime, end: datetime,
                where: list[str], latest: str | None) -> list[dict]:
    """One grouped read by delivery and short flag, with each line's unit and customer as at its
    own time. (BRI this week) -> [{"dimensions": ["27907", "1"], "attribute": "EA",
    "also": {"customer": "Hotel Grand"}, "rows": 1, ...}]"""
    read = await settle_reads.grouped_at(
        db, customer_code, SETTLEMENT, group_by=["delivery_number", "is_short"],
        lookup=item_units.DESCRIPTION_LOOKUP, attribute=item_units.UNIT_ATTRIBUTE,
        key_field="item_number", start=start, end=end, where=list(where),
        shares={"share": ("picked", "expected")}, also={"customer": CUSTOMER}, latest=latest)
    return read.get("rows") or []


def _rows_by(every: list[dict], zeros: list[dict], overs: list[dict], *, key, start: datetime,
             end: datetime) -> dict[str, dict[str, Any]]:
    """The table rows by delivery or by customer; a group with no key is left out, as the page
    leaves out a line with no delivery or no customer.

    ([bread short EA, milk full EA] of 27907) -> {"27907": {lines 2, shortLines 1, partials 1,
    unitsShort {EA: 2.0}, fillRate 0.9, ...}}
    """
    grouped: dict[str, list[dict]] = {}
    for group in every:
        value = key(group)
        if value not in (None, ""):
            grouped.setdefault(str(value), []).append(group)
    zero_counts = _counts(zeros, key)
    over_counts = _counts(overs, key)
    out: dict[str, dict[str, Any]] = {}
    for value, groups in grouped.items():
        report = fill_rate_builder.report_of(
            [{**g, "dimensions": [g["dimensions"][1]]} for g in groups], start=start, end=end)
        short_lines = report.pick_lines - report.lines_in_full - report.lines_unknown
        zero = zero_counts.get(value, 0)
        over = over_counts.get(value, 0)
        lines = sum(int(g["rows"]) for g in groups)
        exact = report.lines_in_full - over
        out[value] = {
            "lines": lines, "shortLines": short_lines, "zeroPicks": zero,
            "partials": short_lines - zero, "over": over, "exact": exact,
            "unassessed": report.lines_unknown,
            "exactPct": 0 if lines == 0 else exact / lines,
            "unitsShort": {u: float(q) for u, q in sorted(report.units_short.items())},
            "fillRate": report.fill_rate,
            "lastActivity": max(str(g["last_at"]) for g in groups),
            "customer": _main_customer(groups),
            # the customer whose lines were short, so a shortage never sits beside another one
            "shortCustomer": _short_customer(groups),
        }
    return out


def _counts(groups: list[dict], key) -> dict[str, int]:
    """Lines per delivery or customer of one filtered read. ([27907: 1 line]) -> {"27907": 1}"""
    out: dict[str, int] = {}
    for group in groups:
        value = key(group)
        if value not in (None, ""):
            out[str(value)] = out.get(str(value), 0) + int(group["rows"])
    return out


def _short_customer(groups: list[dict]) -> str | None:
    """The customer of a delivery's short lines; the names joined when they span several.

    ([Hotel A short, Hotel B full]) -> "Hotel A" ; ([A short, B short]) -> "Hotel A, Hotel B"
    """
    names = sorted({g["also"].get("customer") for g in groups
                    if g["dimensions"][1] is not None and fill_rate_builder.is_short_flag(
                        g["dimensions"][1]) and g["also"].get("customer")})
    return ", ".join(names) or None


def _main_customer(groups: list[dict]) -> str | None:
    """The customer most of a delivery's lines were picked for, the latest on a tie; None when
    none is known. ([Hotel A 3 lines, Hotel B 1 line]) -> "Hotel A" """
    lines: dict[str, int] = {}
    latest: dict[str, str] = {}
    for group in groups:
        customer = group["also"].get("customer")
        if customer:
            lines[customer] = lines.get(customer, 0) + int(group["rows"])
            latest[customer] = max(latest.get(customer, ""), str(group["last_at"]))
    if not lines:
        return None
    return max(lines, key=lambda c: (lines[c], latest[c]))
