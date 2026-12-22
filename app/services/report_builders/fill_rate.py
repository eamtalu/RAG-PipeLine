"""The fill-rate report: units picked of units expected, and order lines fulfilled in full.

The rules (owner, 22 Dec 2026):

- fill rate = (units expected - units short) / units expected. Over-picks never cancel
  shortages: Brighton orders 10 milk and 10 bread and picks 12 milk and 8 bread, so the fill
  rate is 90%, because the extra milk does not replace the missing bread;
- lines fulfilled in full = lines picked in full / lines ordered: 1 of those 2 lines, 50%. A line
  picked over its order counts as fulfilled in full; a partial pick does not.

Neither figure proves stock was missing: a line can be short for another reason, so the report
says what happened, not why. A window with no orders has no figures (None), never 100%.

The figures come from the `pick_release` settlement: one row per pick line a handheld confirmed,
with `expected`, `shortfall` (picked minus expected, negative when short) and the `is_short` flag.
A line nobody confirmed is not in it, so both figures are over the pick lines the handhelds
confirmed, not every order line.

One grouped read per window (by `is_short`), so the counts come from one snapshot and always
add up: short lines, lines in full, and unknown lines, whose expected quantity never arrived.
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
from datetime import datetime
from decimal import Decimal
from typing import Iterable


from app.config.database import async_session
from app.services.analytics import settle_reads

SETTLEMENT = "pick_release"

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
    #: units expected on the lines that can be judged
    units_expected: Decimal
    units_short: Decimal
    #: units picked over the order; shown as evidence, never netted against units short
    units_over: Decimal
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
            "units_expected": _text(self.units_expected), "units_short": _text(self.units_short),
            "units_over": _text(self.units_over),
        }


def figures(
    *, units_expected: Decimal, units_short: Decimal, lines: int, short_lines: int
) -> tuple[float | None, float | None]:
    """The fill rate and the share of lines fulfilled in full; None for a window with no orders.

    >>> figures(units_expected=Decimal(20), units_short=Decimal(2), lines=2, short_lines=1)
    (0.9, 0.5)
    >>> figures(units_expected=Decimal(0), units_short=Decimal(0), lines=0, short_lines=0)
    (None, None)
    """
    fill = None
    if units_expected > 0:
        fill = _strict(max(Decimal(0), (units_expected - units_short) / units_expected))
    in_full = None if lines <= 0 else _strict(Decimal(lines - short_lines) / lines)
    return fill, in_full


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


def report_from_lines(lines: Iterable[PickLineFact], *, site_id: str | None, start: datetime,
                      end: datetime, source: str = SETTLEMENT) -> FillRateReport:
    """The report of canonical pick lines, by the same rules as `build` (chunk 414): another
    source supplies lines, never its own formula.

    >>> r = report_from_lines([PickLineFact(Decimal(10), Decimal(8)),
    ...                        PickLineFact(Decimal(10), Decimal(12))],
    ...                       site_id="BRI", start=datetime(2026, 12, 21),
    ...                       end=datetime(2026, 12, 22))
    >>> r.fill_rate, r.lines_in_full_rate, r.units_short, r.units_over
    (0.9, 0.5, Decimal('2'), Decimal('2'))
    """
    # Step 1: Sort each line into short, in full or unknown, so a line with no expected quantity
    # is in neither figure, and sum units short over short lines only, otherwise an over-pick
    # would cancel a shortage.
    short_lines = full_lines = unknown = 0
    units_expected = units_short = units_over = Decimal(0)
    for line in lines:
        if line.expected is None:
            unknown += 1
            continue
        units_expected += line.expected
        if line.picked < line.expected:
            short_lines += 1
            units_short += line.expected - line.picked
        else:
            full_lines += 1
            units_over += line.picked - line.expected
    # Step 2: Apply the one approved formula, so that every source gives the same figure for
    # the same lines.
    fill, in_full = figures(units_expected=units_expected, units_short=units_short,
                            lines=short_lines + full_lines, short_lines=short_lines)
    return FillRateReport(
        site_id=site_id, window_start=start, window_end=end,
        pick_lines=short_lines + full_lines + unknown, lines_in_full=full_lines,
        lines_unknown=unknown, units_expected=units_expected, units_short=units_short,
        units_over=units_over, fill_rate=fill, lines_in_full_rate=in_full, source=source)


async def build(
    customer_code: str, *, start: datetime, end: datetime, site_id: str | None = None,
    places: tuple[tuple[str | None, str], ...] | None = None,
    session_factory=async_session,
) -> FillRateReport:
    """The fill-rate report of one site (or every site) for the window [start, end).

    `places` are the (company, warehouse) pairs a person's scope reads (`DataScope.site_places`);
    given, only those rows count, so another company's history under the same warehouse code
    never does (review of step M). Without them, `site_id` is read as one warehouse.

    (BRI, 21 Dec: milk 10 ordered 12 picked, bread 10 ordered 8 picked) -> fill 0.9, lines in
    full 0.5, units short 2, units over 2 ; (a line with no expected quantity) -> unknown,
    in neither figure, report incomplete ; (edited rules) -> DefinitionChanged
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
    # Step 3: Judge only the lines with an expected quantity, because a missing one can be
    # neither short nor fulfilled in full; units short are summed over short lines only, so an
    # over-pick never cancels a shortage.
    short_lines, full_lines = int(short.get("rows") or 0), int(full.get("rows") or 0)
    units_expected = _dec(short.get("expected")) + _dec(full.get("expected"))
    units_short = -_dec(short.get("shortfall"))
    fill, in_full = figures(units_expected=units_expected, units_short=units_short,
                            lines=short_lines + full_lines, short_lines=short_lines)
    return FillRateReport(
        site_id=site_id, window_start=start, window_end=end,
        pick_lines=short_lines + full_lines + int(unknown.get("rows") or 0),
        lines_in_full=full_lines, lines_unknown=int(unknown.get("rows") or 0),
        units_expected=units_expected, units_short=units_short,
        units_over=_dec(full.get("shortfall")), fill_rate=fill, lines_in_full_rate=in_full)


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
    return report, rows[:limit], total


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
