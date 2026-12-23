"""The canonical fill-rate facts every fill-rate source must return (plan C10, chunk 414).

The WMS builder, an approved database query and a vendor API all return the same record
(`FillRateReport.to_record`), so the metric's definition and formula never change with the
source. The contract is checked on every read: a field missing, a wrong type or unit, or counts
that do not add up make the source unavailable, never a number.
"""

from __future__ import annotations

from datetime import datetime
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
    """Why the record disagrees with itself, or None: the line counts must add up, the lines'
    shares must fit them, shortages must exist exactly when lines are short, and each rate must
    be the one its counts and shares give (first review of step N, chunk 419).

    >>> good = {"pick_lines": 2, "lines_in_full": 1, "short_lines": 1, "lines_unknown": 0,
    ...         "line_share_sum": "1.8", "units_expected": {"EA": "20"},
    ...         "units_short": {"EA": "2"}, "fill_rate": 0.9, "lines_in_full_rate": 0.5}
    >>> _record_agrees(good), _record_agrees({**good, "fill_rate": 1.0})
    (None, 'fill_rate disagrees with its lines')
    >>> _record_agrees({**good, "line_share_sum": "2"})
    'the lines filled do not fit the short and in-full lines'
    """
    problem = _lines_add_up(record)
    if problem:
        return problem
    if not all(isinstance(record.get(name), dict) for name in ("units_expected", "units_short")):
        return "units are not given per unit"
    judged = record["pick_lines"] - record["lines_unknown"]
    shares = Decimal(str(record["line_share_sum"]))
    # a line in full shares exactly 1 and a short line less than 1, so the sum lies from the
    # lines in full (each short line at nothing) up to, and only without short lines at, all
    is_full_only = record["short_lines"] == 0
    if shares < record["lines_in_full"] or shares > judged or (shares == judged) != is_full_only:
        return "the lines filled do not fit the short and in-full lines"
    if bool(record["units_short"]) == is_full_only:
        return "units short do not match the short lines"
    ordered = record["units_expected"]
    if any(Decimal(str(short)) > Decimal(str(ordered.get(unit, "0")))
           for unit, short in record["units_short"].items()):
        return "more units short than units expected"
    # the builder's own figures, so the check and the formula can never drift apart
    fill, in_full = fill_rate.figures(line_share_sum=shares, lines=judged,
                                      short_lines=judged - record["lines_in_full"])
    for name, implied in (("fill_rate", fill), ("lines_in_full_rate", in_full)):
        given = record[name]
        # the endpoints are exact: 1.0 means nothing short and 0.0 nothing fulfilled, so they
        # take no rounding allowance (sixth review of step N)
        is_endpoint = given in (0.0, 1.0) or implied in (0.0, 1.0)
        allowance = 0.0 if is_endpoint else TOLERANCE
        if (given is None) != (implied is None) or (
                given is not None and abs(given - implied) > allowance):
            return f"{name} disagrees with its lines"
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
        "line_share_sum": FieldRule("quantity"),
        "units_expected": FieldRule("quantities"),
        "units_short": FieldRule("quantities"),
        "units_over": FieldRule("quantities"),
    },
    consistency=_record_agrees,
    # complete means no line without an expected quantity (fourth review of step J part 1)
    completeness=lambda record: record["lines_unknown"] == 0,
)
#: the fill-rate figures a fill-rate source supplies
FILL_RATE_OUTPUTS = ("fill_rate", "lines_in_full_rate", "units_short", "short_lines")
#: the rows that support each figure, so a list reconciles to its count at the same grain: the
#: short lines for the short counts, every pick line for the rates (Gate 2 step J)
SUPPORTING_ROWS = {"short_lines": "short", "units_short": "short", "fill_rate": "all",
                   "lines_in_full_rate": "all"}
#: the count each kind of supporting rows must reconcile to: the rows' total is that count
ROWS_RECONCILE = {"short": "short_lines", "all": "pick_lines"}


def pick_line(expected, picked, unit=None) -> fill_rate.PickLineFact:
    """One source's pick line in canonical fields; a quantity that is not a finite, non-negative
    number, or a unit that is not a short name, refuses the read (second review of step N).

    >>> pick_line(10, 8, "ea")
    PickLineFact(expected=Decimal('10'), picked=Decimal('8'), unit='EA')
    >>> pick_line(None, 3).expected is None, pick_line(1, 1).unit
    (True, 'unknown')
    """
    return fill_rate.PickLineFact(expected=None if expected is None else _quantity(expected),
                                  picked=_quantity(picked), unit=_unit(unit))


def _unit(value) -> str:
    """A unit kind as the report names it, or contract_broken. ("kg") -> "KG" ; (None) ->
    "unknown" ; (7) -> refused"""
    if value is not None and not (isinstance(value, str) and len(value.strip()) <= 16):
        raise AdapterUnavailable("contract_broken", "a unit is not a short name")
    return fill_rate.unit_name(value)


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
        line = pick_line(row.get("expected"), row.get("picked"), row.get("unit"))
    except AdapterUnavailable as broken:
        return broken.detail
    if which == "short":
        if line.expected is None:
            return "a listed short line has no expected quantity"
        if line.picked >= line.expected:
            return "a listed short line was picked in full"
    # a short flag the row carries must be the one its quantities give, an empty one only for a
    # line with no expected quantity (fourth and fifth reviews)
    if "is_short" in row:
        is_short = None if line.expected is None else line.picked < line.expected
        if row["is_short"] is not is_short:
            return "a row's short flag contradicts its quantities"
    return None


def rows_problems(rows, total, record: dict, which: str, limit: int, *, places, start,
                  end) -> list[str]:
    """Why the listed rows cannot support the record's figure; empty when they can.

    (one bread line 10/8 for one short line) -> [] ; (the bread line twice) -> ["a line is
    listed twice"] ; (a complete list of two lines in full for a 90% fill) -> ["the complete
    list gives ..."]
    """
    # Step 1: Check the collection and each row on its own, because a row of another place or
    # time, or one listed twice, would make a list that only looks like the figure's.
    if not isinstance(rows, (tuple, list)) or not all(isinstance(row, dict) for row in rows):
        return ["the rows are not a list of records"]
    problems: list[str] = []
    seen: set = set()
    for row in rows:
        identity = (row.get("company"), row.get("warehouse"), row.get("key"))
        # an identity is text (a company may be none): anything else refuses, never raises
        if not (isinstance(row.get("key"), str) and row["key"]) or not all(
                part is None or isinstance(part, str) for part in identity[:2]):
            problems.append("a row has no valid key, company or warehouse")
            continue
        if identity in seen:
            problems.append("a line is listed twice")
        seen.add(identity)
        if not _in_places(row, places):
            problems.append("a row is outside the scope's places")
        if not _in_window(row.get("at"), start, end):
            problems.append("a row is outside the window")
        problem = row_problem(which, row)
        if problem:
            problems.append(problem)
    # Step 2: Hold the total to the figure's own count, and the rows to the total and limit.
    expected = record.get(ROWS_RECONCILE[which])
    if not isinstance(total, int) or isinstance(total, bool) or total != expected:
        problems.append(f"the rows' total {total!r} is not the count {expected!r}")
    if len(rows) > min(total if isinstance(total, int) else 0, limit):
        problems.append("more rows than the total or the limit")
    # Step 3: A complete list must give the same figure by the one approved formula, and a cut
    # one may show no more than it, otherwise it contradicts the figure it is shown beside.
    if not problems:
        problems += _recomputed(rows, record, which, start, end,
                                is_complete=len(rows) == total)
    return sorted(set(problems))


#: the counts and quantities a list adds up to, so a cut list can be held below them
ADDITIVE = ("short_lines", "pick_lines", "lines_in_full", "lines_unknown")
#: the quantities per unit a list adds up to, held below the record's unit by unit
PER_UNIT = ("units_expected", "units_short", "units_over")


def _recomputed(rows, record: dict, which: str, start, end, *, is_complete: bool) -> list[str]:
    """Why the list's own figures contradict the record's; empty when they agree: a complete
    list gives the same figures, a cut one no count or quantity above the record's (fourth
    review of step J part 1)."""
    lines = [pick_line(row.get("expected"), row.get("picked"), row.get("unit")) for row in rows]
    own = fill_rate.report_from_lines(lines, site_id=None, start=start, end=end).to_record()
    fields = (("short_lines", "units_short") if which == "short" else
              ("pick_lines", "lines_in_full", "lines_unknown", "units_expected",
               "units_short", "units_over", "fill_rate", "lines_in_full_rate"))
    # every list, short-only or not, cut or complete, adds up to no more than the record in
    # any count or quantity, unit by unit (fifth review: a short line of 25 ordered beside 20)
    above = [name for name in ADDITIVE
             if Decimal(str(own[name])) > Decimal(str(record.get(name)))]
    above += [name for name in PER_UNIT if _above_per_unit(own[name], record.get(name))]
    # every list's short lines are held to the record's short lines' shares: each side's
    # shares less one per line in full (second and third reviews of chunk 419)
    own_shares = Decimal(own["line_share_sum"])
    given_shares = Decimal(str(record.get("line_share_sum")))
    own_short = own_shares - own["lines_in_full"]
    given_short = given_shares - record["lines_in_full"]
    if own_short > given_short and not shares_agree(own_short, given_short,
                                                    record["pick_lines"]):
        above.append("line_share_sum")
    if which == "short":
        given_shares = given_short
    problems = [f"the list shows more {', '.join(above)} than its figure"] if above else []
    if is_complete:
        differ = [name for name in fields if not _same(own[name], record.get(name))]
        # a complete short list holds every short line, so its shares are the record's shares
        # less one per line in full (chunk 419); shares are fractions, so they agree within
        # the decimal precision their sum was carried at, never exactly (review of chunk 419)
        if not shares_agree(own_shares, given_shares, record["pick_lines"]):
            differ.append("line_share_sum")
        problems += [f"the complete list gives other {', '.join(differ)}"] if differ else []
    return problems


#: how far two sums of line shares may differ per line: decimal division carries 28 digits, so
#: adding and subtracting whole lines can only move the last few
SHARE_PRECISION = Decimal("1e-20")


def shares_agree(own: Decimal, given: Decimal, lines: int) -> bool:
    """Whether two sums of line shares are the same within decimal precision.

    >>> third = Decimal(1) / Decimal(3)
    >>> shares_agree(third, (Decimal(1) + third) - 1, 2), shares_agree(third, Decimal("0.3"), 2)
    (True, False)
    """
    return abs(own - given) <= SHARE_PRECISION * max(1, lines)


def _above_per_unit(own: dict, given) -> bool:
    """Whether a list holds more of any unit than the record does (a unit it lacks holds 0).

    >>> _above_per_unit({"EA": "2"}, {"EA": "2", "KG": "1"}), _above_per_unit({"KG": "1"}, {})
    (False, True)
    """
    given = given if isinstance(given, dict) else {}
    return any(Decimal(str(quantity)) > Decimal(str(given.get(unit, "0")))
               for unit, quantity in own.items())


def _same(own, given) -> bool:
    """Whether two figures agree: quantities as decimals, per unit unit by unit, rates exactly
    or within rounding."""
    if isinstance(own, dict) or isinstance(given, dict):
        return (isinstance(own, dict) and isinstance(given, dict) and own.keys() == given.keys()
                and all(_same(own[unit], given[unit]) for unit in own))
    if isinstance(own, str) or isinstance(given, str):
        try:
            return Decimal(str(own)) == Decimal(str(given))
        except InvalidOperation:
            return False
    if isinstance(own, float) and isinstance(given, (int, float)):
        return abs(own - given) <= TOLERANCE
    return own == given


def _in_places(row: dict, places) -> bool:
    """Whether the row's company and warehouse are a pair of the scope (no company: any)."""
    return any(row.get("warehouse") == warehouse
               and (company is None or row.get("company") == company)
               for company, warehouse in places)


def _in_window(at, start, end) -> bool:
    """Whether a row's time with a zone is in [start, end)."""
    try:
        instant = datetime.fromisoformat(str(at))
    except ValueError:
        return False
    return instant.tzinfo is not None and start <= instant < end
