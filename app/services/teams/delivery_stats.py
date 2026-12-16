"""The rules of the Deliveries page (chunk 357): picked versus delivered, per customer and delivery.

Pure: no database, no clock. `deliveries_page.py` reads the facts and calls these; the tests pin
each rule (tests/test_delivery_stats_chunk357.py).

An order line is followed Picked -> Loaded -> Delivered -> Accepted. Picked is the quantity of its
picks; Loaded is the part whose package was load-scanned onto a van. Delivered and Accepted need a
proof of delivery feed that does not exist yet, so they are None, "not known", never a number, and
nothing is claimed about the door. A delivery does not match when a line lost quantity, and where
it went missing is the first step that drops.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone, tzinfo
from decimal import Decimal

#: The steps a line passes, in order; the first that drops is where it went missing.
STEPS = ("load", "delivered", "accepted")
#: How many lost lines a delivery carries in its row, and how many mismatches a customer lists.
LOST_LINES = 20
CUSTOMER_MISMATCHES = 8
#: How many deliveries an item must be missing from, for one customer, to be a pattern (SPEC 6).
REPEAT_TIMES = 2


def first_drop(picked: Decimal, loaded: Decimal | None, delivered: Decimal | None,
               accepted: Decimal | None) -> str | None:
    """The first step at which a line has less than at the step before, or None when none drops.
    A step that is not known (None) is skipped: nothing is claimed about it.

    >>> first_drop(Decimal(4), Decimal(2), None, None), first_drop(Decimal(4), Decimal(4), Decimal(3), Decimal(3))
    ('load', 'delivered')
    >>> first_drop(Decimal(4), Decimal(4), Decimal(4), Decimal(2)), first_drop(Decimal(4), Decimal(4), None, None)
    ('accepted', None)
    """
    before = picked
    for step, value in zip(STEPS, (loaded, delivered, accepted)):
        if value is None:
            continue
        if value < before:
            return step
        before = value
    return None


def credit_match(*, credited: Decimal, missing: Decimal) -> str:
    """How a credit note line compares with what the records say went missing from that line.
    "nothing_missing" is a credit to check: the records say the whole quantity arrived.

    >>> credit_match(credited=Decimal(1), missing=Decimal(1)), credit_match(credited=Decimal(2), missing=Decimal(1))
    ('matches', 'more_than_missing')
    >>> credit_match(credited=Decimal(1), missing=Decimal(0))
    'nothing_missing'
    """
    if missing <= 0:
        return "nothing_missing"
    return "more_than_missing" if credited > missing else "matches"


def _text(value: Decimal) -> str:
    """A quantity as plain text, without the zeros a decimal column pads it with.

    >>> _text(Decimal("4.000")), _text(Decimal("0.50")), _text(Decimal("0"))
    ('4', '0.5', '0')
    """
    text = format(value.normalize(), "f")
    return text if text not in ("-0", "") else "0"


def lines_of(picks: list[dict], loaded: set[tuple], now: datetime, *, late_hours: int) -> list[dict]:
    """Each order line of each delivery with how much of it was picked, loaded, is missing, is
    still waiting for its load scan, or cannot be followed. A package is its site and its number
    together, in `loaded` too, because two sites use the same numbers.

    (4 picked: 3 into P1, 1 into P2; only P1 load-scanned; picked 30 h ago) -> picked 4, loaded 3, missing 1 ;
    (picked 1 h ago, not scanned) -> waiting, not missing ; (a pick with no package number) -> unfollowed
    """
    # Step 1: A package is late from its last pick, not its first, so one still being filled is
    # never called missing while lines are going into it
    last_pick: dict[tuple, datetime] = {}
    for pick in picks:
        if pick["package"]:
            key = (pick["site_id"], pick["package"])
            last_pick[key] = max(last_pick.get(key, pick["at"]), pick["at"])
    # Step 2: Every pick adds its quantity to its line, in the bucket its package is in
    lines: dict[tuple, dict] = {}
    for pick in picks:
        key = (pick["site_id"], pick["delivery"], pick["order"], pick["line"], pick["item"])
        line = lines.setdefault(key, {
            "site_id": pick["site_id"], "company": pick["company"], "delivery": pick["delivery"], "order": pick["order"],
            "line": pick["line"], "item": pick["item"], "picked": Decimal(0), "loaded": Decimal(0),
            "missing": Decimal(0), "waiting": Decimal(0), "unfollowed": Decimal(0), "last_pick_at": pick["at"]})
        quantity = pick["quantity"] or Decimal(0)
        line["picked"] += quantity
        line["last_pick_at"] = max(line["last_pick_at"], pick["at"])
        package = (pick["site_id"], pick["package"])
        if not pick["package"]:
            # not followed is not lost: without a package number the line cannot be traced to a scan
            line["unfollowed"] += quantity
        elif package in loaded:
            line["loaded"] += quantity
        elif now - last_pick[package] >= timedelta(hours=late_hours):
            line["missing"] += quantity
        else:
            line["waiting"] += quantity
    return list(lines.values())


def _missing_words(lost: list[dict], is_never_loaded: bool) -> str:
    """What is missing from a delivery, in plain words.

    (one line, 3 of 4 loaded) -> "Item A 3 of 4" ; (one line, none loaded) -> "Item A not loaded" ;
    (two lines, none loaded) -> "2 lines never loaded" ; (nothing of the delivery scanned) -> "Never load-scanned"
    """
    if not lost:
        return ""
    if is_never_loaded:
        return "Never load-scanned"
    if len(lost) == 1:
        one = lost[0]
        if one["loaded"] > 0:
            return f"{one['name']} {_text(one['loaded'])} of {_text(one['picked'])}"
        return f"{one['name']} not loaded"
    if all(one["loaded"] == 0 for one in lost):
        return f"{len(lost)} lines never loaded"
    return f"{len(lost)} lines short at loading"


def deliveries_of(lines: list[dict], labels: dict[tuple, dict], names: dict[str, str], units: dict[tuple, str],
                  tz: tzinfo = timezone.utc) -> list[dict]:
    """One row per delivery: who it is for, its lines at each step, whether it matches and what is
    missing, newest day first. `labels` gives the customer, route and departure day by (site,
    delivery), read from the package labels; a delivery with no label keeps None for each.

    (delivery 35130: 2 lines, one short at loading) -> {"state": "mismatch", "first_drop": "load",
    "lines": 2, "lines_loaded": 1, "lines_missing": 1, "missing_words": "Item A 3 of 4", ...}
    """
    grouped: dict[tuple, list[dict]] = {}
    for line in lines:
        grouped.setdefault((line["site_id"], line["delivery"]), []).append(line)
    out = []
    for (site_id, delivery), its_lines in grouped.items():
        label = labels.get((site_id, delivery), {})
        # Step 1: The lines that lost quantity, named, in line order, for the row and the panel
        lost = sorted(
            ({"line": ln["line"], "order": ln["order"], "item": ln["item"],
              "name": names.get(str(ln["item"])) or str(ln["item"]),
              "unit": units.get((ln["company"], str(ln["item"]))),
              "picked": ln["picked"], "loaded": ln["picked"] - ln["missing"] - ln["waiting"]}
             for ln in its_lines if ln["missing"] > 0),
            key=lambda one: (str(one["order"]), str(one["line"]).zfill(8)))
        waiting = [ln for ln in its_lines if ln["waiting"] > 0 and ln["missing"] == 0]
        is_never_loaded = bool(lost) and len(lost) == len(its_lines) and all(one["loaded"] == 0 for one in lost)
        last_pick_at = max(ln["last_pick_at"] for ln in its_lines)
        day: date = label.get("day") or last_pick_at.astimezone(tz).date()
        # Step 2: The delivery's state; the door steps stay None until a proof of delivery feed exists
        state = "mismatch" if lost else "waiting" if waiting else "matched"
        out.append({
            "key": f"{site_id}:{delivery}", "site_id": site_id, "delivery": delivery,
            "customer": label.get("customer"), "route": label.get("route"), "postcode": label.get("postcode"),
            "day": day.isoformat(), "last_pick_at": last_pick_at.astimezone(tz).isoformat(),
            "state": state, "first_drop": "load" if lost else None, "is_never_loaded": is_never_loaded,
            "lines": len(its_lines), "lines_loaded": len(its_lines) - len(lost) - len(waiting),
            "lines_missing": len(lost), "lines_waiting": len(waiting),
            "lines_delivered": None, "lines_accepted": None,
            "missing_words": _missing_words(lost, is_never_loaded),
            "lost": [{**one, "picked": _text(one["picked"]), "loaded": _text(one["loaded"])} for one in lost[:LOST_LINES]],
            "matched_lines": len(its_lines) - len(lost),
        })
    return sorted(out, key=lambda d: (d["day"], d["delivery"]), reverse=True)


def totals(deliveries: list[dict]) -> dict:
    """The figures of a window: deliveries, how many do not match, the order lines at each known
    step, the customers affected and the one hit most.

    ([two deliveries, both short at loading]) -> {"deliveries": 2, "mismatched": 2, "lines_picked": 4, ...}
    """
    mismatched = [d for d in deliveries if d["state"] == "mismatch"]
    # Step 1: The customer with the most deliveries that do not match; more lines missing breaks a tie
    hits: dict[str, list[int]] = {}
    for d in mismatched:
        if d["customer"]:
            entry = hits.setdefault(d["customer"], [0, 0])
            entry[0] += 1
            entry[1] += d["lines_missing"]
    top = min(hits.items(), key=lambda kv: (-kv[1][0], -kv[1][1], kv[0]), default=None)
    return {
        "deliveries": len(deliveries), "mismatched": len(mismatched),
        "waiting": sum(1 for d in deliveries if d["state"] == "waiting"),
        "explained": sum(1 for d in deliveries if d["state"] == "explained"),
        "lines_picked": sum(d["lines"] for d in deliveries),
        "lines_loaded": sum(d["lines_loaded"] for d in deliveries),
        "lines_missing": sum(d["lines_missing"] for d in deliveries),
        "customers_affected": len(hits),
        "top_customer": {"name": top[0], "times": top[1][0]} if top else None,
    }


def customers_of(deliveries: list[dict]) -> list[dict]:
    """One row per customer over the period: its deliveries, how many did not match, its lines,
    each delivery day, the items that keep going missing and its latest mismatches. A delivery
    whose customer is not known belongs to nobody's row.

    (Customer A: 3 deliveries, Item A not loaded on 2) -> {"deliveries": 3, "mismatched": 2,
    "repeats": [{"item": "102660", "name": "Item A", "times": 2, "how": "not loaded"}], ...}
    """
    grouped: dict[str, list[dict]] = {}
    for d in deliveries:
        if d["customer"]:
            grouped.setdefault(d["customer"], []).append(d)
    out = []
    for customer, rows in grouped.items():
        # Step 1: Each day the customer had a delivery, oldest first, for the month strip
        days: dict[str, dict] = {}
        for d in rows:
            day = days.setdefault(d["day"], {"day": d["day"], "deliveries": 0, "lines_missing": 0})
            day["deliveries"] += 1
            day["lines_missing"] += d["lines_missing"]
        # Step 2: An item missing from two deliveries or more is a pattern; once is not
        items: dict[str, dict] = {}
        for d in rows:
            for one in d["lost"]:
                entry = items.setdefault(str(one["item"]), {"item": str(one["item"]), "name": one["name"], "times": 0,
                                                             "how": "not loaded"})
                entry["times"] += 1
        repeats = sorted((e for e in items.values() if e["times"] >= REPEAT_TIMES), key=lambda e: (-e["times"], e["name"]))
        mismatches = [d for d in rows if d["state"] == "mismatch"]
        out.append({
            "customer": customer, "routes": sorted({d["route"] for d in rows if d["route"]}),
            "postcode": next((d["postcode"] for d in rows if d["postcode"]), None),
            "deliveries": len(rows), "mismatched": len(mismatches),
            "lines_picked": sum(d["lines"] for d in rows), "lines_missing": sum(d["lines_missing"] for d in rows),
            "days": [days[k] for k in sorted(days)], "repeats": repeats,
            "mismatches": mismatches[:CUSTOMER_MISMATCHES],
        })
    return sorted(out, key=lambda c: (-c["mismatched"], c["customer"]))
