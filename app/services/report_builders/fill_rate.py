"""The fill-rate report: each pick line's share filled, and order lines fulfilled in full.

The rules (owner, 22 and 23 Dec 2026):

- fill rate = the average of each judged pick line's share filled, each line capped at 100%.
  Brighton orders 10 milk and 10 bread and picks 12 milk and 8 bread: milk counts 100%, bread
  80%, so the fill rate is 90%; the extra milk never hides the missing bread. Every line weighs
  the same, so 1 KG of cheese and 40 tins are never added as units;
- lines fulfilled in full = lines picked in full / lines ordered: 1 of those 2 lines, 50%. A line
  picked over its order counts as fulfilled in full; a partial pick does not;
- units short and units over are reported per unit kind from the item list ("2 EA, 3 KG"), never
  summed across kinds; an item with no known unit is "unknown", never counted as EA.

Neither figure proves stock was missing: a line can be short for another reason, so the report
says what happened, not why. A window with no orders has no figures (None), never 100%.

The figures come from the `pick_release` settlement: one row per pick line a handheld confirmed,
with `expected`, `shortfall` (picked minus expected, negative when short) and the `is_short` flag.
A line nobody confirmed is not in it, so both figures are over the pick lines the handhelds
confirmed, not every order line.

The counts come from one grouped read per place (by `is_short`), so they always add up: short
lines, lines in full, and unknown lines, whose expected quantity never arrived. Every judged line
is then read one by one in the same snapshot (its share, and its unit as at its own time), and
the lines read must be exactly the lines counted (chunk 419).
An unknown line is never counted as fulfilled in full: it is left out of both figures, counted
in `lines_unknown`, and makes the report incomplete (review, 22 Dec 2026).

The settlement's rules are editable, and the grouping trusts its `is_short` flag, so before
reading, every input of the calculation is checked against the approved definition: the source
method and the key (`APPROVED_SOURCE`), and every part of the rules for `expected`, `picked`,
`shortfall` and `is_short` (`APPROVED_RULES`), the success-only filter on `picked` included. An
edit refuses the report (`DefinitionChanged`) rather than let "shortfall < -5", or a `picked`
that also sums refused calls, turn an 8-of-10 pick into 100% (second and third reviews).

The check and the read run in one short read-only session at REPEATABLE READ, so they see one
database snapshot: an edit that rewrites the rules and rebuilds the rows while the report runs
can never pair the checked rules with rows settled under other ones (third review).

The rates are returned unrounded, so one unit short in 25,000 is 0.99996, never 1.0; the page
keeps "100%" for exact fulfilment.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo
from decimal import Decimal
from typing import Iterable


from app.config.database import async_session
from app.persistence.repositories.customer_repository import get_customer_timezone
from app.services.analytics import item_units, settle_reads

SETTLEMENT = "pick_release"
#: the unit of a line whose item has no known unit (the Stock page's word for it)
UNKNOWN_UNIT = "unknown"
#: the most short (or in-full) lines one window may hold; more refuses the report rather than cut
#: it
MAX_LINES = 50_000

#: what the settlement reads and how it keys a row: one row per confirmed pick line
APPROVED_SOURCE = {"reads": ["ConfirmPickLine"], "key": ["attr:ReportingNumber"]}
#: every part of the rules the two figures rest on; anything else refuses the report
RULE_PARTS = ("rule", "field", "left", "right", "op", "right_value", "statuses", "only")
APPROVED_RULES = {
    "expected": {"rule": "first", "field": "attr:ExpectedQuantity"},
    "picked": {"rule": "sum", "field": "attr:QuantityPicked", "statuses": ["success"]},
    "shortfall": {"rule": "difference", "left": "picked", "right": "expected"},
    "is_short": {"rule": "flag", "left": "shortfall", "op": "<", "right_value": "0"},
}


class DefinitionChanged(settle_reads.ReadProblem):
    """The settlement's rules for the figures are not the approved ones, so no report is given."""


@dataclass(frozen=True, slots=True)
class FillRateReport:
    """One window's fill rate and lines fulfilled in full, with the evidence behind them."""

    site_id: str | None
    window_start: datetime
    window_end: datetime
    #: pick lines the handhelds confirmed in the window, unknown ones included
    pick_lines: int
    lines_in_full: int
    #: lines whose expected quantity never arrived; in neither figure
    lines_unknown: int
    #: the judged lines' shares filled, added up: the fill rate's numerator
    line_share_sum: Decimal
    #: units ordered on the judged lines per unit kind
    units_expected: dict[str, Decimal]
    #: units short per unit kind, over short lines only
    units_short: dict[str, Decimal]
    #: units picked over the order per unit kind; shown as evidence, never netted against
    #: units short
    units_over: dict[str, Decimal]
    fill_rate: float | None
    lines_in_full_rate: float | None
    source: str = SETTLEMENT

    @property
    def is_complete(self) -> bool:
        return self.lines_unknown == 0

    def to_record(self) -> dict:
        """The report as plain JSON data, for a page row or a stored workflow step."""
        return {
            "site_id": self.site_id, "source": self.source,
            "window": {"start": self.window_start.isoformat(), "end": self.window_end.isoformat()},
            "fill_rate": self.fill_rate, "lines_in_full_rate": self.lines_in_full_rate,
            "pick_lines": self.pick_lines, "lines_in_full": self.lines_in_full,
            "lines_unknown": self.lines_unknown, "is_complete": self.is_complete,
            "short_lines": self.pick_lines - self.lines_in_full - self.lines_unknown,
            "line_share_sum": _text(self.line_share_sum),
            "units_expected": _per_unit_text(self.units_expected),
            "units_short": _per_unit_text(self.units_short),
            "units_over": _per_unit_text(self.units_over),
        }


def figures(
    *, line_share_sum: Decimal, lines: int, short_lines: int
) -> tuple[float | None, float | None]:
    """The fill rate and the share of lines fulfilled in full; None for a window with no orders.

    >>> figures(line_share_sum=Decimal("1.8"), lines=2, short_lines=1)
    (0.9, 0.5)
    >>> figures(line_share_sum=Decimal(0), lines=0, short_lines=0)
    (None, None)
    """
    if lines <= 0:
        return None, None
    fill = _strict(min(Decimal(1), max(Decimal(0), line_share_sum / lines)))
    return fill, _strict(Decimal(lines - short_lines) / lines)


def line_share(expected: Decimal, picked: Decimal) -> Decimal:
    """One judged line's share filled, capped at 100%; a line of nothing ordered is filled.

    >>> line_share(Decimal(10), Decimal(8)), line_share(Decimal(10), Decimal(12))
    (Decimal('0.8'), Decimal('1'))
    >>> line_share(Decimal(0), Decimal(0))
    Decimal('1')
    """
    if expected <= 0 or picked >= expected:
        return Decimal(1)
    return max(Decimal(0), picked) / expected


def _strict(share: Decimal) -> float:
    """The share as a float that is 1.0 or 0.0 only when it is exactly so: a float would round
    a millionth short of a trillion units to 1.0, shown as 100% (fifth review of step N).

    >>> _strict(Decimal("0.9999999999999999999")) < 1.0, _strict(Decimal(1)), _strict(Decimal(0))
    (True, 1.0, 0.0)
    >>> _strict(Decimal("1E-30")) > 0.0
    True
    """
    value = float(share)
    if value == 1.0 and share < 1:
        return math.nextafter(1.0, 0.0)
    if value == 0.0 and share > 0:
        return math.nextafter(0.0, 1.0)
    return value


@dataclass(frozen=True, slots=True)
class PickLineFact:
    """One confirmed pick line in canonical fields, from any source; expected None is unknown."""

    expected: Decimal | None
    picked: Decimal
    #: the line's unit kind from the item list (EA, KG, CS); None when the item has none
    unit: str | None = None


def report_from_lines(lines: Iterable[PickLineFact], *, site_id: str | None, start: datetime,
                      end: datetime, source: str = SETTLEMENT) -> FillRateReport:
    """The report of canonical pick lines, by the same rules as `build` (chunk 414): another
    source supplies lines, never its own formula.

    >>> r = report_from_lines([PickLineFact(Decimal(10), Decimal(8), "EA"),
    ...                        PickLineFact(Decimal(10), Decimal(12), "EA")],
    ...                       site_id="BRI", start=datetime(2026, 12, 21),
    ...                       end=datetime(2026, 12, 22))
    >>> r.fill_rate, r.lines_in_full_rate, r.units_short, r.units_over
    (0.9, 0.5, {'EA': Decimal('2')}, {'EA': Decimal('2')})
    """
    # Step 1: Sort each line into short, in full or unknown, so a line with no expected quantity
    # is in neither figure, and add each judged line's own share, otherwise a big line would
    # outweigh a small one and units of different kinds would be added.
    short_lines = full_lines = unknown = 0
    share_sum = Decimal(0)
    units_expected: dict[str, Decimal] = {}
    units_short: dict[str, Decimal] = {}
    units_over: dict[str, Decimal] = {}
    for line in lines:
        if line.expected is None:
            unknown += 1
            continue
        share_sum += line_share(line.expected, line.picked)
        unit = unit_name(line.unit)
        if line.expected > 0:
            units_expected[unit] = units_expected.get(unit, Decimal(0)) + line.expected
        if line.picked < line.expected:
            short_lines += 1
            units_short[unit] = units_short.get(unit, Decimal(0)) + line.expected - line.picked
        else:
            full_lines += 1
            if line.picked > line.expected:
                units_over[unit] = units_over.get(unit, Decimal(0)) + line.picked - line.expected
    # Step 2: Apply the one approved formula, so that every source gives the same figure for
    # the same lines.
    fill, in_full = figures(line_share_sum=share_sum, lines=short_lines + full_lines,
                            short_lines=short_lines)
    return FillRateReport(
        site_id=site_id, window_start=start, window_end=end,
        pick_lines=short_lines + full_lines + unknown, lines_in_full=full_lines,
        lines_unknown=unknown, line_share_sum=share_sum, units_expected=units_expected,
        units_short=units_short, units_over=units_over, fill_rate=fill,
        lines_in_full_rate=in_full, source=source)


def unit_name(unit: str | None) -> str:
    """A line's unit kind as reported: upper case, or "unknown" when the item has none; naming
    a unit twice gives the same name, so a listed row's unit reads back as it was written.

    >>> unit_name(" kg"), unit_name(None), unit_name(""), unit_name(unit_name(None))
    ('KG', 'unknown', 'unknown', 'unknown')
    """
    name = (unit or "").strip().upper()
    return UNKNOWN_UNIT if name in ("", UNKNOWN_UNIT.upper()) else name


async def build(
    customer_code: str, *, start: datetime, end: datetime, site_id: str | None = None,
    places: tuple[tuple[str | None, str], ...] | None = None,
    session_factory=async_session,
) -> FillRateReport:
    """The fill-rate report of one site (or every site) for the window [start, end).

    `places` are the (company, warehouse) pairs a person's scope reads (`DataScope.site_places`);
    given, only those rows count, so another company's history under the same warehouse code
    never does (review of step M). Without them, `site_id` is read as one warehouse.

    (BRI, 21 Dec: milk 10 ordered 12 picked, bread 10 ordered 8 picked, both EA) -> fill 0.9,
    lines in full 0.5, units short {EA: 2}, units over {EA: 2} ; (a line with no expected
    quantity) -> unknown, in neither figure, report incomplete ; (edited rules) ->
    DefinitionChanged
    """
    if places is None:
        places = ((None, site_id),) if site_id else ((None, None),)
    places = distinct_places(places)
    async with session_factory() as db:
        # Step 1: Fix one read-only snapshot for the check and the read, otherwise an edit
        # committed between them would pair the checked rules with rows settled under others.
        await db.connection(execution_options={"isolation_level": "REPEATABLE READ",
                                               "postgresql_readonly": True})
        return await _report(db, customer_code, start=start, end=end, site_id=site_id,
                             places=places)


async def _report(db, customer_code: str, *, start: datetime, end: datetime,
                  site_id: str | None, places) -> FillRateReport:
    """The report read inside the caller's snapshot (`build` and `build_with_rows`)."""
    # Step 1: Check the settlement still has the approved source and rules, because the
    # grouping below trusts its short flag.
    row, _settlement = await settle_reads.declared(db, customer_code, SETTLEMENT)
    check_definition(row.definition or {})
    # Step 2: Read each place's lines grouped by the short flag, all in this snapshot, so
    # the short, in-full and unknown counts always add up.
    totals: dict = {}
    for company, warehouse in places:
        where = [f"warehouse=={warehouse}"] if warehouse else []
        where += [f"company=={company}"] if company else []
        out = await settle_reads.grouped(db, customer_code, SETTLEMENT,
                                         group_by=["is_short"], start=start, end=end,
                                         where=where, limit=3)
        for row in out.get("rows") or []:
            _add(totals.setdefault(_flag(row["dimensions"][0]), {}), row)
    short, full, unknown = totals.get(True, {}), totals.get(False, {}), totals.get(None, {})
    short_lines, full_lines = int(short.get("rows") or 0), int(full.get("rows") or 0)
    # Step 3: Read each short line with its own time, and the lines in full summed by item, in
    # the same snapshot: a short line has its own share, a line in full shares exactly 100%, and
    # a line's unit is the one its item had when it was picked.
    shorts = await _short_lines(db, customer_code, start, end, places)
    full_items = await _full_items(db, customer_code, start, end, places)
    if len(shorts) != short_lines or sum(row["lines"] for row in full_items) != full_lines:
        raise settle_reads.ReadProblem(["the lines read are not the lines counted"])
    units = await item_units.unit_reader(
        db, customer_code, {(row["company"], row["item"]) for row in [*shorts, *full_items]})
    # Step 4: Read an item's lines in full one by one on a day its unit changed, so a case
    # picked on Monday is never added to an each picked on Friday.
    tz = ZoneInfo(await get_customer_timezone(db, customer_code))
    fulls = await _full_spans(db, customer_code, full_items, units, start, end, tz)
    # Step 5: Apply the one formula: a line in full shares 100%, a short line its own share,
    # and quantities are added per unit kind only.
    share_sum = Decimal(full_lines)
    units_expected: dict[str, Decimal] = {}
    units_short: dict[str, Decimal] = {}
    units_over: dict[str, Decimal] = {}
    for row in shorts:
        share_sum += line_share(row["expected"], row["picked"])
        unit = unit_name(units.unit(row["company"], row["item"], row["at"] or end))
        _add_to(units_expected, unit, row["expected"])
        _add_to(units_short, unit, row["expected"] - row["picked"])
    for row in fulls:
        unit = unit_name(units.unit(row["company"], row["item"], row["at"]))
        _add_to(units_expected, unit, row["expected"])
        _add_to(units_over, unit, row["over"])
    fill, in_full = figures(line_share_sum=share_sum, lines=short_lines + full_lines,
                            short_lines=short_lines)
    return FillRateReport(
        site_id=site_id, window_start=start, window_end=end,
        pick_lines=short_lines + full_lines + int(unknown.get("rows") or 0),
        lines_in_full=full_lines, lines_unknown=int(unknown.get("rows") or 0),
        line_share_sum=share_sum, units_expected=units_expected, units_short=units_short,
        units_over=units_over, fill_rate=fill, lines_in_full_rate=in_full)


def _add_to(totals: dict[str, Decimal], unit: str, quantity: Decimal) -> None:
    """Add a positive quantity to its unit's total; nothing is added for zero."""
    if quantity > 0:
        totals[unit] = totals.get(unit, Decimal(0)) + quantity


async def _short_lines(db, customer_code: str, start, end, places) -> list[dict]:
    """Each short line of the places, one group per line: its company, item, time and
    quantities.

    (BRI: bread 10 ordered 8 picked at 09:00) -> [{company None, item "item-BREAD", at 09:00,
    expected 10, picked 8}] ; (more than MAX_LINES) -> ReadProblem, never a cut list
    """
    out: list[dict] = []
    for company, warehouse in places:
        read = await settle_reads.grouped(
            db, customer_code, SETTLEMENT,
            group_by=["key", "company", "item_number", "event_time"], start=start, end=end,
            where=["is_short==1", *_place(company, warehouse)], limit=MAX_LINES)
        if read.get("truncated"):
            raise settle_reads.ReadProblem(["too many short lines to weigh one by one"])
        for row in read.get("rows") or []:
            _key, row_company, item, at = row["dimensions"]
            out.append({"company": row_company, "item": item, "at": _instant(at),
                        "expected": _dec(row.get("expected")), "picked": _dec(row.get("picked"))})
    return out


async def _full_items(db, customer_code: str, start, end, places) -> list[dict]:
    """The lines in full of each place summed by company, item and local day: how many, units
    ordered and units over. A group per item and day, so a busy week of full picks is a few
    thousand rows, never one per line (second review of chunk 419).

    (BRI: milk 10 ordered 12 picked on 21 Dec) -> [{place (None, BRI), company None, item
    "item-MILK", day 21 Dec, lines 1, expected 10, over 2}]
    """
    out: list[dict] = []
    for place in places:
        read = await settle_reads.grouped(
            db, customer_code, SETTLEMENT, group_by=["company", "item_number", "day"],
            start=start, end=end, where=["is_short==0", *_place(*place)], limit=MAX_LINES)
        if read.get("truncated"):
            raise settle_reads.ReadProblem(["too many items picked in full to read"])
        for row in read.get("rows") or []:
            row_company, item, day = row["dimensions"]
            out.append({"place": place, "company": row_company, "item": item, "day": _day(day),
                        "lines": int(row.get("rows") or 0), "expected": _dec(row.get("expected")),
                        "over": _dec(row.get("shortfall"))})
    return out


async def _full_spans(db, customer_code: str, full_items: list[dict], units, start, end,
                      tz) -> list[dict]:
    """The lines in full by item, each with a moment its unit is read at: a day whose unit held
    all day keeps its group; the lines of an item on a day its unit changed are read one by one,
    in one read per place and such day, whatever the number of items that changed then (third
    review of chunk 419).

    (milk EA all week) -> [{milk, 21 Dec, at 21 Dec 00:00, ...}] ; (salt CS until Wed 12:00, EA
    after) -> salt's Wednesday lines each at its own time, its other days as groups
    """
    out: list[dict] = []
    changed: dict[tuple, set] = {}
    # Step 1: Keep each day group whose item kept one unit that day, read as at the day's start
    # within the window, and note the items whose unit changed during their day.
    for group in full_items:
        day_start, day_end = _day_span(group["day"], tz, start, end)
        if units.changes(group["company"], group["item"], day_start, day_end):
            changed.setdefault((group["place"], group["day"]), set()).add(
                (group["company"], group["item"]))
        else:
            out.append({**group, "at": day_start})
    # Step 2: Read those days' lines in full one by one, once per place and day, so every line
    # of a changed item takes the unit its item had at the line's own time.
    for (place, day), items in changed.items():
        day_start, day_end = _day_span(day, tz, start, end)
        read = await settle_reads.grouped(
            db, customer_code, SETTLEMENT, group_by=["company", "item_number", "event_time"],
            start=day_start, end=day_end, where=["is_short==0", *_place(*place)],
            limit=MAX_LINES)
        if read.get("truncated"):
            raise settle_reads.ReadProblem(["too many lines in full on a day of unit changes"])
        for row in read.get("rows") or []:
            row_company, item, at = row["dimensions"]
            if (row_company, item) in items:
                out.append({"place": place, "company": row_company, "item": item, "day": day,
                            "at": _instant(at), "lines": int(row.get("rows") or 0),
                            "expected": _dec(row.get("expected")),
                            "over": _dec(row.get("shortfall"))})
    if sum(part["lines"] for part in out) != sum(group["lines"] for group in full_items):
        raise settle_reads.ReadProblem(["the lines of a unit change are not the lines counted"])
    return out


def _day(value) -> date:
    """A day bucket as a date. ("2026-12-21") -> date(2026, 12, 21)"""
    return value if isinstance(value, date) and not isinstance(value, datetime) else \
        date.fromisoformat(str(value)[:10])


def _day_span(day: date, tz, start: datetime, end: datetime) -> tuple[datetime, datetime]:
    """A local day as instants, clipped to the window.

    >>> from zoneinfo import ZoneInfo
    >>> span = _day_span(date(2026, 12, 21), ZoneInfo("Europe/London"),
    ...                  datetime(2026, 12, 21, 6, tzinfo=ZoneInfo("UTC")),
    ...                  datetime(2026, 12, 28, tzinfo=ZoneInfo("UTC")))
    >>> [moment.isoformat() for moment in span]
    ['2026-12-21T06:00:00+00:00', '2026-12-22T00:00:00+00:00']
    """
    first = datetime.combine(day, time.min, tzinfo=tz)
    return max(first, start), min(first + timedelta(days=1), end)


def _instant(value) -> datetime | None:
    """A line's time as an aware instant. ("2026-12-21T09:00:00+00:00") -> 09:00 UTC ; None ->
    None"""
    if value is None or isinstance(value, datetime):
        return value
    return datetime.fromisoformat(str(value))


def _place(company: str | None, warehouse: str | None) -> list[str]:
    """The filters of one place. ("701", "BRI") -> ["warehouse==BRI", "company==701"]"""
    return ([f"warehouse=={warehouse}"] if warehouse else []) + (
        [f"company=={company}"] if company else [])


#: which rows support each figure: the short lines, or every pick line
SUPPORTING = {"short": ["is_short==1"], "all": []}
#: the most supporting rows one read returns; the total still counts every one
MAX_ROWS = 200


async def build_with_rows(
    customer_code: str, *, start: datetime, end: datetime, site_id: str | None,
    places: tuple[tuple[str | None, str], ...], which: str, limit: int,
    session_factory=async_session,
) -> tuple[FillRateReport, list[dict], int]:
    """The report and the pick lines that support one of its figures, from one snapshot, so the
    list always reconciles to the count at the same grain (Gate 2 step J, acceptance test 35).

    (BRI 21 Dec, "short", limit 50) -> (report with short_lines 1, [the bread line 10/8], 1) ;
    ("all", limit 1) -> (report, [one of 2 lines], 2)
    """
    if which not in SUPPORTING:
        raise ValueError(f"no supporting rows {which!r}")
    limit = max(1, min(int(limit), MAX_ROWS))
    places = distinct_places(places)
    async with session_factory() as db:
        # Step 1: Fix one read-only snapshot for the check, the figures and the rows, otherwise
        # the list could be read after a row was settled that the count never saw.
        await db.connection(execution_options={"isolation_level": "REPEATABLE READ",
                                               "postgresql_readonly": True})
        report = await _report(db, customer_code, start=start, end=end, site_id=site_id,
                               places=places)
        # Step 2: List each place's supporting lines in the same snapshot, the total counting
        # every one even when the list is cut at the limit.
        rows: list[dict] = []
        total = 0
        for company, warehouse in places:
            where = list(SUPPORTING[which])
            where += [f"warehouse=={warehouse}"] if warehouse else []
            where += [f"company=={company}"] if company else []
            out = await settle_reads.listed(db, customer_code, SETTLEMENT, start=start, end=end,
                                            where=where, limit=limit)
            total += int(out.get("total") or 0)
            rows += [_line_of(row) for row in out.get("rows") or []]
        # Step 3: Name each listed line's unit as the report does, so a list's shortages per
        # unit can be checked against the figure's (chunk 419).
        rows = rows[:limit]
        units = await item_units.unit_reader(
            db, customer_code, {(row["company"], row["item"]) for row in rows})
    for row in rows:
        row["unit"] = unit_name(units.unit(row["company"], row["item"],
                                           _instant(row.get("at")) or end))
    return report, rows, total


def _line_of(row: dict) -> dict:
    """One settled pick line in canonical fields: its key, time, place and quantities."""
    values = row.get("attributes") or {}
    return {"key": "/".join(str(part) for part in row.get("key") or []),
            "at": row.get("event_time"), "company": row.get("company"),
            "warehouse": row.get("warehouse"), "item": row.get("item_number"),
            "expected": _plain(values.get("expected")), "picked": _plain(values.get("picked")),
            "is_short": _flag(values.get("is_short"))}


def _plain(value) -> str | None:
    """A quantity as plain text. (Decimal('8.000')) -> '8' ; None -> None"""
    return None if value is None else _text(_dec(value))


def check_definition(definition: dict) -> None:
    """Nothing when the settlement reads, keys and settles as approved; else DefinitionChanged.

    >>> rules = [{"name": n, **r} for n, r in APPROVED_RULES.items()]
    >>> approved = {**APPROVED_SOURCE, "values": rules}
    >>> check_definition(approved)
    >>> check_definition({**approved, "key": ["delivery_number"]})
    Traceback (most recent call last):
    ...
    app.services.report_builders.fill_rate.DefinitionChanged: key is not the approved one
    """
    problems = [f"{part} is not the approved one" for part, want in APPROVED_SOURCE.items()
                if _norm(definition.get(part)) != _norm(want)]
    try:
        check_rules(definition.get("values") or [])
    except DefinitionChanged as error:
        problems += error.problems
    if problems:
        raise DefinitionChanged(problems)


def check_rules(values: list[dict]) -> None:
    """Nothing when the settlement's rules for the figures are the approved ones; else refuse.

    >>> approved = [{"name": n, **r} for n, r in APPROVED_RULES.items()]
    >>> check_rules(approved)
    >>> check_rules(approved[:3] + [{**approved[3], "right_value": "-5"}])
    Traceback (most recent call last):
    ...
    app.services.report_builders.fill_rate.DefinitionChanged: is_short is not the approved rule
    """
    by_name = {value.get("name"): value for value in values}
    changed = [name for name, rule in APPROVED_RULES.items()
               if name not in by_name
               or any(_norm(by_name[name].get(part)) != _norm(rule.get(part))
                      for part in RULE_PARTS)]
    if changed:
        raise DefinitionChanged([f"{name} is not the approved rule" for name in changed])


def _norm(value):
    """A rule part compared as written: nothing, empty and null are the same; lists in order.

    >>> _norm(None) == _norm([]) == _norm(""), _norm(["success"]), _norm(0)
    (True, ['success'], '0')
    """
    if value in (None, "", []):
        return None
    if isinstance(value, list):
        return [str(item) for item in value]
    return str(value)


def _flag(value) -> bool | None:
    """The settled short flag as a truth value; None when it could not be worked out.

    >>> _flag("1"), _flag("0"), _flag(None)
    (True, False, None)
    """
    if value is None:
        return None
    return str(value).strip().lower() in ("1", "true", "t")


def distinct_places(places) -> tuple[tuple[str | None, str | None], ...]:
    """The places with no row counted twice: one entry per (company, warehouse), and a warehouse
    read for every company replaces its company-specific entries (third review of step M).

    >>> distinct_places((("701", "BRI"), ("701", "BRI"), (None, "LON"), ("701", "LON")))
    (('701', 'BRI'), (None, 'LON'))
    """
    every_company = {warehouse for company, warehouse in places if company is None}
    kept = [(None if warehouse in every_company else company, warehouse)
            for company, warehouse in places]
    return tuple(dict.fromkeys(kept))


def _add(into: dict, row: dict) -> None:
    """Add one place's summed group into the total of its group."""
    into["rows"] = int(into.get("rows") or 0) + int(row.get("rows") or 0)
    for name in ("expected", "shortfall"):
        if row.get(name) is not None:
            into[name] = _dec(into.get(name)) + _dec(row.get(name))


def _dec(value) -> Decimal:
    """A summed value as a Decimal; nothing summed is 0. ("-2") -> Decimal('-2') ; None -> 0"""
    return Decimal(str(value)) if value is not None else Decimal(0)


def _text(value: Decimal) -> str:
    """A unit total as text without trailing zeros. (Decimal('2.000')) -> '2'"""
    return format(value.normalize(), "f")


def _per_unit_text(totals: dict[str, Decimal]) -> dict[str, str]:
    """Per-unit totals as text, in unit order. ({"KG": 3, "EA": 2}) -> {"EA": "2", "KG": "3"}"""
    return {unit: _text(totals[unit]) for unit in sorted(totals)}
