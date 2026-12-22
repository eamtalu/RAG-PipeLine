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
reading, the rules for `expected`, `picked`, `shortfall` and `is_short` are checked against the
approved definition (`APPROVED_RULES`); an edited rule refuses the report (`DefinitionChanged`)
rather than let "shortfall < -5" turn an 8-of-10 pick into 100% (second review).

The rates are returned unrounded, so one unit short in 25,000 is 0.99996, never 1.0; the page
keeps "100%" for exact fulfilment.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from sqlalchemy.ext.asyncio import AsyncSession

from app.services.analytics import settle_reads

SETTLEMENT = "pick_release"

#: the rules the two figures rest on; any other rule for these values refuses the report
APPROVED_RULES = {
    "expected": {"rule": "first", "field": "attr:ExpectedQuantity"},
    "picked": {"rule": "sum", "field": "attr:QuantityPicked"},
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
        fill = float(max(Decimal(0), (units_expected - units_short) / units_expected))
    in_full = None if lines <= 0 else (lines - short_lines) / lines
    return fill, in_full


async def build(
    db: AsyncSession, customer_code: str, *, start: datetime, end: datetime,
    site_id: str | None = None,
) -> FillRateReport:
    """The fill-rate report of one site (or every site) for the window [start, end).

    (BRI, 21 Dec: milk 10 ordered 12 picked, bread 10 ordered 8 picked) -> fill 0.9, lines in
    full 0.5, units short 2, units over 2 ; (a line with no expected quantity) -> unknown,
    in neither figure, report incomplete ; (a window with no picks) -> every figure None
    """
    # Step 1: Check the settlement still has the approved rules, because the grouping below
    # trusts its short flag and an edited rule would make short lines read as in full.
    row, _settlement = await settle_reads.declared(db, customer_code, SETTLEMENT)
    check_rules((row.definition or {}).get("values") or [])
    # Step 2: Read the lines grouped by the short flag in one query, so the short, in-full and
    # unknown counts come from one snapshot and always add up.
    where = [f"warehouse=={site_id}"] if site_id else []
    out = await settle_reads.grouped(db, customer_code, SETTLEMENT, group_by=["is_short"],
                                     start=start, end=end, where=where, limit=3)
    groups = {_flag(row["dimensions"][0]): row for row in out.get("rows") or []}
    short, full, unknown = groups.get(True, {}), groups.get(False, {}), groups.get(None, {})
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
               or any(str(by_name[name].get(key)) != str(want) for key, want in rule.items())]
    if changed:
        raise DefinitionChanged([f"{name} is not the approved rule" for name in changed])


def _flag(value) -> bool | None:
    """The settled short flag as a truth value; None when it could not be worked out.

    >>> _flag("1"), _flag("0"), _flag(None)
    (True, False, None)
    """
    if value is None:
        return None
    return str(value).strip().lower() in ("1", "true", "t")


def _dec(value) -> Decimal:
    """A summed value as a Decimal; nothing summed is 0. ("-2") -> Decimal('-2') ; None -> 0"""
    return Decimal(str(value)) if value is not None else Decimal(0)


def _text(value: Decimal) -> str:
    """A unit total as text without trailing zeros. (Decimal('2.000')) -> '2'"""
    return format(value.normalize(), "f")
