"""The canonical fill-rate facts every fill-rate source must return (plan C10, chunk 414).

The WMS builder, an approved database query and a vendor API all return the same record
(`FillRateReport.to_record`), so the metric's definition and formula never change with the
source. The contract is checked on every read: a field missing, a wrong type or unit, or counts
that do not add up make the source unavailable, never a number.
"""

from __future__ import annotations

from decimal import Decimal, InvalidOperation

from app.services.report_builders import fill_rate
from app.services.source_adapters.contract import AdapterUnavailable, FactContract, FieldRule

#: how far a rate may differ from the one its supporting facts give (float rounding only)
TOLERANCE = 1e-9
#: the largest quantity a source may report, and its finest step (third review of step N): a
#: warehouse line is never a trillion units or a millionth of one, and bounded quantities keep
#: every sum inside decimal arithmetic's range
MAX_QUANTITY = Decimal(10) ** 12
QUANTUM = Decimal("0.000001")


def _record_agrees(record: dict) -> str | None:
    """Why the record disagrees with itself, or None: the line counts must add up and each rate
    must be the one its counts and quantities give (first review of step N).

    >>> good = {"pick_lines": 2, "lines_in_full": 1, "short_lines": 1, "lines_unknown": 0,
    ...         "units_expected": "20", "units_short": "2", "fill_rate": 0.9,
    ...         "lines_in_full_rate": 0.5}
    >>> _record_agrees(good), _record_agrees({**good, "fill_rate": 1.0})
    (None, 'fill_rate disagrees with its units')
    """
    problem = _lines_add_up(record)
    if problem:
        return problem
    expected, short = Decimal(str(record["units_expected"])), Decimal(str(record["units_short"]))
    if short > expected:
        return "more units short than units expected"
    judged = record["pick_lines"] - record["lines_unknown"]
    # the builder's own figures, so the check and the formula can never drift apart
    fill, in_full = fill_rate.figures(units_expected=expected, units_short=short, lines=judged,
                                      short_lines=judged - record["lines_in_full"])
    for name, implied in (("fill_rate", fill), ("lines_in_full_rate", in_full)):
        given = record[name]
        # the endpoints are exact: 1.0 means nothing short and 0.0 nothing fulfilled, so they
        # take no rounding allowance (sixth review of step N)
        is_endpoint = given in (0.0, 1.0) or implied in (0.0, 1.0)
        allowance = 0.0 if is_endpoint else TOLERANCE
        if (given is None) != (implied is None) or (
                given is not None and abs(given - implied) > allowance):
            unit = "units" if name == "fill_rate" else "lines"
            return f"{name} disagrees with its {unit}"
    return None


def _lines_add_up(record: dict) -> str | None:
    """Why the line counts disagree, or None.

    >>> _lines_add_up({"pick_lines": 3, "lines_in_full": 1, "short_lines": 1, "lines_unknown": 1})
    >>> _lines_add_up({"pick_lines": 2, "lines_in_full": 1, "short_lines": 5, "lines_unknown": 0})
    'short, in-full and unknown lines do not add up to the pick lines'
    """
    parts = record["lines_in_full"] + record["short_lines"] + record["lines_unknown"]
    if parts != record["pick_lines"]:
        return "short, in-full and unknown lines do not add up to the pick lines"
    return None


FILL_RATE_CONTRACT = FactContract(
    fields={
        "fill_rate": FieldRule("rate", is_nullable=True),
        "lines_in_full_rate": FieldRule("rate", is_nullable=True),
        "pick_lines": FieldRule("count"),
        "lines_in_full": FieldRule("count"),
        "lines_unknown": FieldRule("count"),
        "short_lines": FieldRule("count"),
        "units_expected": FieldRule("quantity"),
        "units_short": FieldRule("quantity"),
        "units_over": FieldRule("quantity"),
    },
    consistency=_record_agrees,
)
#: the fill-rate figures a fill-rate source supplies
FILL_RATE_OUTPUTS = ("fill_rate", "lines_in_full_rate", "units_short", "short_lines")
#: the rows that support each figure, so a list reconciles to its count at the same grain: the
#: short lines for the short counts, every pick line for the rates (Gate 2 step J)
SUPPORTING_ROWS = {"short_lines": "short", "units_short": "short", "fill_rate": "all",
                   "lines_in_full_rate": "all"}
#: the count each kind of supporting rows must reconcile to: the rows' total is that count
ROWS_RECONCILE = {"short": "short_lines", "all": "pick_lines"}


def pick_line(expected, picked) -> fill_rate.PickLineFact:
    """One source's pick line in canonical fields; a quantity that is not a finite, non-negative
    number refuses the read (second review of step N).

    >>> pick_line(10, 8)
    PickLineFact(expected=Decimal('10'), picked=Decimal('8'))
    >>> pick_line(None, 3).expected is None
    True
    """
    return fill_rate.PickLineFact(expected=None if expected is None else _quantity(expected),
                                  picked=_quantity(picked))


def _quantity(value) -> Decimal:
    """A finite, non-negative quantity, or contract_broken. (8) -> Decimal('8') ; (-1) -> refused"""
    try:
        if isinstance(value, bool):
            raise InvalidOperation
        quantity = Decimal(str(value))
    except InvalidOperation:
        raise AdapterUnavailable("contract_broken", "a quantity is not a number") from None
    if not quantity.is_finite() or quantity < 0:
        raise AdapterUnavailable("contract_broken", "a quantity is negative or not finite")
    if quantity > MAX_QUANTITY or quantity != quantity.quantize(QUANTUM):
        raise AdapterUnavailable("contract_broken", "a quantity is outside the supported range")
    return quantity


def row_problem(which: str, row: dict) -> str | None:
    """Why a listed row cannot support its figure, or None (second review of step J part 1):
    a short line must have an expected and a picked quantity, picked under expected; any line
    must have a picked quantity and an expected one or none (unknown).

    >>> row_problem("short", {"expected": "10", "picked": "8"})
    >>> row_problem("short", {"expected": "10", "picked": "10"})
    'a listed short line was picked in full'
    >>> row_problem("all", {"expected": None, "picked": "3"})
    """
    try:
        line = pick_line(row.get("expected"), row.get("picked"))
    except AdapterUnavailable as broken:
        return broken.detail
    if which == "short":
        if line.expected is None:
            return "a listed short line has no expected quantity"
        if line.picked >= line.expected:
            return "a listed short line was picked in full"
    return None
