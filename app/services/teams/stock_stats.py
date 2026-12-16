"""The Stock page's arithmetic (chunk 344): count sessions, what each one means, loads and unit sums.

Pure: no database, no clock. `stock_page.py` reads the facts and calls these; the tests pin each rule
on the live case that taught it (a 55 each "shortage" at A01B on 14 Dec 2026 was a miscount the
recount cleared 24 minutes later).
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation

#: One count line of a place: (at, count number, lot, counted, balance, who counted).
Line = tuple

WASTE_LOCATION = "WASTE"
UNKNOWN_UNIT = "unknown"


def dec(value) -> Decimal | None:
    """A quantity as a Decimal, or None when it is empty or not a number.

    >>> dec("59.788000"), dec(""), dec("x"), dec(None)
    (Decimal('59.788000'), None, None, None)
    """
    try:
        return Decimal(str(value)) if value not in (None, "") else None
    except InvalidOperation:
        return None


def plain(value: Decimal) -> str:
    """A quantity as a person writes it: no trailing zeros, no exponent.

    >>> plain(Decimal("7.000000")), plain(Decimal("1E+1")), plain(Decimal("-20")), plain(Decimal("0.0"))
    ('7', '10', '-20', '0')
    """
    text = format(value.normalize(), "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def _total(lines: Iterable[Line], index: int) -> Decimal | None:
    values = [dec(line[index]) for line in lines]
    return None if any(v is None for v in values) else sum(values, Decimal(0))


def place_sessions(lines: list[Line]) -> list[dict]:
    """The count sessions of one place, oldest first, each with its first figures and its latest.

    A lot counted twice in a session is a recount: the later line replaces the first in the total,
    and the first is kept beside it so a cleared miscount can be told from a shortage.

    >>> from datetime import datetime as d
    >>> s = place_sessions([(d(2026, 12, 14, 13, 1), "543", "L1", "15", "34", "A"),
    ...                     (d(2026, 12, 14, 13, 25), "543", "L1", "34", "34", "A")])[0]
    >>> s["first_counted"], s["counted"], s["balance"]
    (Decimal('15'), Decimal('34'), Decimal('34'))
    """
    # Step 1: Group the lines by count number, because a session is one count of the location; an
    # older fact without a number is its own session per moment, so two counts are never mixed
    groups: dict[tuple, list[Line]] = {}
    for line in sorted(lines, key=lambda line: line[0]):
        groups.setdefault((line[1], None) if line[1] else ("", line[0]), []).append(line)
    sessions = []
    for (number, _moment), session in groups.items():
        # Step 2: Keep the first and the later line of each lot, so the total is the recount's
        # and the first count is still there to compare it with
        first: dict[str, Line] = {}
        last: dict[str, Line] = {}
        for line in session:
            first.setdefault(line[2] or "", line)
            last[line[2] or ""] = line
        counted, balance = _total(last.values(), 3), _total(last.values(), 4)
        if counted is None or balance is None:
            continue
        latest = max(last.values(), key=lambda line: line[0])
        sessions.append({
            "number": number, "at": latest[0], "who": latest[5], "lots": len(last),
            "counted": counted, "balance": balance,
            "first_at": min(line[0] for line in first.values()),
            "first_counted": _total(first.values(), 3) or Decimal(0),
            "first_balance": _total(first.values(), 4) or Decimal(0),
            "is_recounted": any(first[lot] is not last[lot] for lot in last),
            "lot_lines": [{"lot": lot, "counted": dec(line[3]), "balance": dec(line[4])} for lot, line in last.items()],
        })
    return sorted(sessions, key=lambda s: s["at"])


def place_events(sessions: list[dict], has_gap: Callable[[Decimal, Decimal], bool], moves: Iterable[dict] = (),
                 covered_from: datetime | None = None) -> list[dict]:
    """What the counts of one place mean now: a shortage, an overage, a recording error or a posted
    adjustment; nothing when the latest count simply agrees. `moves` are the handheld movements at
    the place, which decide whether a balance changed because a count was posted or because stock
    moved; a count older than `covered_from`, where the movements start, is never called posted.

    (first 15 of 70, recount 70 of 70) -> recording_error / cleared_by_recount ;
    (10 of 30, recount 10 of 30) -> shortage, is_recounted ;
    (lots 0 of 7 and 47 of 40) -> recording_error / wrong_lot ;
    (yesterday 10 of 30, today 10 of 10) -> posted ;
    (yesterday 10 of 30, 20 picked, today 10 of 10) -> nothing: the pick explains the balance
    """
    if not sessions:
        return []
    latest = sessions[-1]
    base = {"at": latest["at"], "who": latest["who"], "lots": latest["lots"], "counted": latest["counted"],
            "balance": latest["balance"], "gap": latest["counted"] - latest["balance"],
            "is_recounted": latest["is_recounted"]}
    # Step 1: A gap in the latest count stands, because nothing later has spoken against it
    if has_gap(latest["counted"], latest["balance"]):
        return [{**base, "group": "shortage" if base["gap"] < 0 else "overage", "reason": None}]
    # Step 2: The latest count agrees; a first count in the same session that did not was a
    # miscount, otherwise it would be shown as stock that went missing
    if latest["is_recounted"] and has_gap(latest["first_counted"], latest["first_balance"]):
        return [{**base, "group": "recording_error", "reason": "cleared_by_recount",
                 "first_counted": latest["first_counted"], "first_balance": latest["first_balance"],
                 "first_gap": latest["first_counted"] - latest["first_balance"], "first_at": latest["first_at"],
                 "minutes": int((latest["at"] - latest["first_at"]).total_seconds() // 60)}]
    # Step 3: The total agrees but a lot does not: stock counted against the wrong lot, because
    # what one lot lacks another holds
    if is_wrong_lot(latest["lot_lines"], has_gap):
        return [{**base, "group": "recording_error", "reason": "wrong_lot"}]
    # Step 4: The count before had a gap and the system now holds what was counted then, after the
    # movements since: the count was posted, which is the nearest thing this data has to a
    # confirmed write-off or write-on. The movements matter, otherwise 20 picked from a balance of
    # 30 would read as the count of 10 being posted
    if len(sessions) > 1:
        before = sessions[-2]
        pairs = tie_outs([before, latest], list(moves), covered_from)
        is_posted = bool(pairs) and pairs[0]["is_tie"] and pairs[0]["basis"] == "count"
        if has_gap(before["counted"], before["balance"]) and is_posted:
            return [{**base, "group": "posted", "reason": None, "at": before["at"], "who": before["who"],
                     "counted": before["counted"], "balance": before["balance"],
                     "gap": before["counted"] - before["balance"], "posted_by": latest["at"]}]
    return []


TIE_TOLERANCE = Decimal("0.01")


def tie_outs(sessions: list[dict], moves: list[dict], covered_from: datetime | None = None) -> list[dict]:
    """Each pair of consecutive counts of one place, and whether the movements between them explain
    the change in the system balance; a first count with a gap ties whether or not it was posted.
    A pair whose first count is older than covered_from, the moment the movements start, is left out.

    (30 of 30, then 6 picked and 12 moved in, then system 36) -> tie, moved 6, expected 36 ;
    (the same, then system 30) -> not a tie, unexplained -6 ;
    (10 of 30, nothing moved, then system 10) -> tie on the count ; (then system 30) -> tie on the balance ;
    (a receipt in between) -> has_receipt, never a tie and never unexplained: receipts are in purchase units
    """
    pairs = []
    for before, after in zip(sessions, sessions[1:]):
        # Step 1: Leave out a pair the movements do not cover from its first count on, otherwise
        # the missing movements read as a change nothing explains
        if covered_from and before["at"] < covered_from:
            continue
        # Step 2: Add up what the handhelds moved between the two counts, because only a change
        # they do not explain is worth a supervisor's time
        moved = Decimal(0)
        has_receipt = False
        for move in moves:
            if before["at"] < move["at"] < after["first_at"]:
                if move["what"] == "received":
                    # a receipt is in the purchase unit (cases of an item kept in each), so it cannot
                    # be added to the balance here; the pair is set aside instead of guessed at
                    has_receipt = True
                    continue
                quantity = dec(move["quantity"]) or Decimal(0)
                moved += quantity if move["what"] == "moved in" else -quantity
        # Step 3: Compare with what the system held at the second count, from the first count's
        # figure and from its balance, because a count is posted hours later or not at all
        system_now = after["first_balance"]
        on_count, on_balance = before["counted"] + moved, before["balance"] + moved
        gap_count, gap_balance = system_now - on_count, system_now - on_balance
        basis = "count" if abs(gap_count) <= abs(gap_balance) else "balance"
        unexplained = gap_count if basis == "count" else gap_balance
        pairs.append({"from_at": before["at"], "to_at": after["first_at"], "counted_then": before["counted"],
                      "moved": moved, "expected": on_count if basis == "count" else on_balance,
                      "system_now": system_now, "unexplained": unexplained, "basis": basis,
                      "has_receipt": has_receipt, "is_tie": not has_receipt and abs(unexplained) < TIE_TOLERANCE})
    return pairs


def is_wrong_lot(lot_lines: list[dict], has_gap: Callable[[Decimal, Decimal], bool]) -> bool:
    """Whether a session's lots show stock counted against the wrong lot: one lot short by a real
    gap while another is over, or the other way round.

    (lots 0 of 7 and 47 of 40) -> True ; (lots 45 of 50 and 45.9 of 50) -> False, nothing holds the rest
    """
    known = [lot for lot in lot_lines if lot["counted"] is not None and lot["balance"] is not None]
    has_short = any(lot["counted"] < lot["balance"] for lot in known)
    has_over = any(lot["counted"] > lot["balance"] for lot in known)
    return has_short and has_over and any(has_gap(lot["counted"], lot["balance"]) for lot in known)


def load_gaps(picks: list[dict], loaded: set[tuple], now: datetime, *, late_hours: int) -> dict:
    """Packages picked against packages load-scanned, and the ones late for their scan. A package is
    its site and its number together, in `loaded` too, because two sites can use the same number.

    (P1 picked 30 h ago and never scanned, P2 scanned, P3 picked 1 h ago) -> picked 3, loaded 1,
    not_loaded 2, late [P1] ; a pick line with no package number is counted on its own
    """
    packages: dict[tuple, dict] = {}
    no_package = 0
    # Step 1: One entry per package with its latest pick, because a package is late from the
    # moment its last line went in, not its first
    for pick in picks:
        if not pick["package"]:
            no_package += 1
            continue
        entry = packages.setdefault((pick.get("site_id"), pick["package"]), {
            "package": pick["package"], "site_id": pick.get("site_id"), "delivery": pick["delivery"],
            "staging": pick["staging"], "at": pick["at"], "lines": 0})
        entry["lines"] += 1
        if pick["at"] >= entry["at"]:
            # the package is where its last line was put, so the lane and delivery follow the last pick
            entry.update(at=pick["at"], staging=pick["staging"], delivery=pick["delivery"])
    missing = [p for key, p in packages.items() if key not in loaded]
    # Step 2: Late only after the allowance, otherwise every package still on the dock at the
    # time of the sweep would be an exception
    late = [{**p, "hours": int((now - p["at"]).total_seconds() // 3600)}
            for p in missing if now - p["at"] >= timedelta(hours=late_hours)]
    return {"picked": len(packages), "loaded": len(packages) - len(missing), "not_loaded": len(missing),
            "no_package_lines": no_package, "late": sorted(late, key=lambda p: p["at"])}


def unit_totals(pairs: Iterable[tuple[str | None, object]]) -> dict[str, str]:
    """Quantities added per unit, never across units; a quantity that is not a number is left out.

    >>> unit_totals([("EA", "3"), ("KG", "1.5"), ("EA", "4"), (None, "2"), ("KG", "x")])
    {'EA': '7', 'KG': '1.5', 'unknown': '2'}
    """
    totals: dict[str, Decimal] = {}
    for unit, quantity in pairs:
        value = dec(quantity)
        if value is not None:
            key = unit or UNKNOWN_UNIT
            totals[key] = totals.get(key, Decimal(0)) + value
    return {unit: plain(total) for unit, total in totals.items()}
