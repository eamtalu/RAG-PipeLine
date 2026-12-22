"""The fill-rate report: units picked of units expected, and order lines fulfilled in full.

The rules (owner, 22 Dec 2026):

- fill rate = (units expected - units short) / units expected. Over-picks never cancel
  shortages: Brighton orders 10 milk and 10 bread and picks 12 milk and 8 bread, so the fill
  rate is 90%, because the extra milk does not replace the missing bread;
- lines fulfilled in full = lines picked in full / lines ordered: 1 of those 2 lines, 50%. A line
  picked over its order counts as fulfilled in full; a partial pick does not.

Neither figure proves stock was missing: a line can be short for another reason, so the report
says what happened, not why. A window with no orders has no figures (None), never 100%.

The figures come from the `pick_release` settlement: one row per release with `expected` and
`shortfall` (picked minus expected, negative when short). Two bounded reads per window: every
row, and the short rows.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from sqlalchemy.ext.asyncio import AsyncSession

from app.services.analytics import settle_reads

SETTLEMENT = "pick_release"


@dataclass(frozen=True, slots=True)
class FillRateReport:
    """One window's fill rate and lines fulfilled in full, with the evidence behind them."""

    site_id: str | None
    window_start: datetime
    window_end: datetime
    lines_ordered: int
    lines_in_full: int
    units_expected: Decimal
    units_short: Decimal
    #: units picked over the order; shown as evidence, never netted against units short
    units_over: Decimal
    fill_rate: float | None
    lines_in_full_rate: float | None
    source: str = SETTLEMENT

    def to_record(self) -> dict:
        """The report as plain JSON data, for a page row or a stored workflow step."""
        return {
            "site_id": self.site_id, "source": self.source,
            "window": {"start": self.window_start.isoformat(), "end": self.window_end.isoformat()},
            "fill_rate": self.fill_rate, "lines_in_full_rate": self.lines_in_full_rate,
            "lines_ordered": self.lines_ordered, "lines_in_full": self.lines_in_full,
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
        fill = float(round(max(Decimal(0), (units_expected - units_short) / units_expected), 4))
    in_full = None if lines <= 0 else round((lines - short_lines) / lines, 4)
    return fill, in_full


async def build(
    db: AsyncSession, customer_code: str, *, start: datetime, end: datetime,
    site_id: str | None = None,
) -> FillRateReport:
    """The fill-rate report of one site (or every site) for the window [start, end).

    (BRI, 21 Dec: milk 10 ordered 12 picked, bread 10 ordered 8 picked) -> fill 0.9, lines in
    full 0.5, units short 2, units over 2 ; (a window with no picks) -> every figure None
    """
    # Step 1: Read every release and then the short ones, because units short must be summed
    # over short lines only, otherwise an over-pick elsewhere would hide a shortage.
    where = [f"warehouse=={site_id}"] if site_id else []
    every = await _total(db, customer_code, start, end, where)
    short = await _total(db, customer_code, start, end, [*where, "shortfall<0"])
    # Step 2: Turn the sums into the evidence and the two figures.
    lines, short_lines = int(every.get("rows") or 0), int(short.get("rows") or 0)
    units_expected = _dec(every.get("expected"))
    units_short = -_dec(short.get("shortfall"))
    units_over = _dec(every.get("shortfall")) + units_short
    fill, in_full = figures(units_expected=units_expected, units_short=units_short, lines=lines,
                            short_lines=short_lines)
    return FillRateReport(
        site_id=site_id, window_start=start, window_end=end, lines_ordered=lines,
        lines_in_full=lines - short_lines, units_expected=units_expected,
        units_short=units_short, units_over=units_over, fill_rate=fill,
        lines_in_full_rate=in_full)


async def _total(db: AsyncSession, customer_code: str, start: datetime, end: datetime,
                 where: list[str]) -> dict:
    """The one summed row of the settlement over the window and filters; {} when none."""
    out = await settle_reads.grouped(db, customer_code, SETTLEMENT, group_by=[], start=start,
                                     end=end, where=where, limit=1)
    return (out.get("rows") or [{}])[0]


def _dec(value) -> Decimal:
    """A summed value as a Decimal; nothing summed is 0. ("-2") -> Decimal('-2') ; None -> 0"""
    return Decimal(str(value)) if value is not None else Decimal(0)


def _text(value: Decimal) -> str:
    """A unit total as text without trailing zeros. (Decimal('2.000')) -> '2'"""
    return format(value.normalize(), "f")
