"""The Stock controller agent (step 9): the stock counts the handhelds report (Quick Stock Count,
`ReportCount`) carry the counted quantity and the system balance; a count that disagrees with
the system is a finding. Its level follows the size of the gap in the item's basic unit, learned
by the item description lookup (chunk 335, `advisories/levels.py`): 2 cases short is high, 2 kg
medium, a few each low, rounding dust nothing, and a location counted empty is high when the
system expected at least the unit's medium limit and medium below it. An item short on several releases this week is a second kind of finding, per
site, raised from 5 releases in 7 days and levelled by how many. Both read the facts the pipeline already keeps.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo

from sqlalchemy import and_, func, literal_column, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.persistence.models.analytics_fact import AnalyticsFact
from app.services.advisories import kinds, level_settings, levels, not_raised
from app.services.advisories.registry import Finding, Findings
from app.services.analytics import lookup_store
from app.services.analytics.settle_reads import ReadProblem, UnknownSettlement
from app.services.analytics_agent.tools import aggregate_releases

logger = logging.getLogger(__name__)

COUNT_METHOD = "ReportCount"
LOOKBACK_HOURS = 24
MIN_GAP_UNITS = Decimal("2")
MIN_GAP_SHARE = Decimal("0.10")
#: chunk 335 (owner 15 Dec 2026): raised from 5 short releases in 7 days, the medium band
CHRONIC_RELEASES = levels.RELEASE_BANDS[1]
#: Every qualifying item is raised, not only the top ten; this only bounds the read
CHRONIC_READ_LIMIT = 500
#: A release short by less than this many units is rounding dust, not a short (chunk 325: on live
#: data LIME was short by 0.00004 on each of 9 releases and raised as an item short this week).
SHORT_TOLERANCE = "0.01"
#: The company comes last, so the positions the existing readers use do not move (chunk 231).
ITEM_GROUP = ["item_number", "lookup:item description.ItemDescription", "warehouse", "company"]
DESCRIPTION_LOOKUP, DESCRIPTION_ATTRIBUTE = "item description", "ItemDescription"
#: chunk 335: the item's basic unit (CS, EA, KG), learned from the live balance calls
UNIT_ATTRIBUTE = "basic_uom"


def _dec(value) -> Decimal | None:
    try:
        return Decimal(str(value)) if value not in (None, "") else None
    except InvalidOperation:
        return None


def plain(value: Decimal) -> str:
    """A quantity as a person writes it: no trailing zeros, no exponent.

    >>> plain(Decimal("7.000000")), plain(Decimal("59.788000")), plain(Decimal("1E+1")), plain(Decimal("13.33"))
    ('7', '59.788', '10', '13.33')
    """
    text = format(value.normalize(), "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def variance_of(counted, balance) -> tuple[Decimal, Decimal | None] | None:
    """The gap between a count and the system, and its share of the balance; None when too small
    (under two units, or under a tenth), unless the location counted empty.

    >>> variance_of("2", "4"), variance_of("97.5", "97.5"), variance_of("0", "13.33")
    ((Decimal('-2'), Decimal('0.5')), None, (Decimal('-13.33'), Decimal('1')))
    >>> variance_of("8", "7"), variance_of("0", "1")
    (None, (Decimal('-1'), Decimal('1')))
    """
    c, b = _dec(counted), _dec(balance)
    if c is None or b is None:
        return None
    gap = c - b
    if gap == 0 or (abs(gap) < MIN_GAP_UNITS and not (c == 0 and b > 0)):
        return None
    share = (abs(gap) / b) if b > 0 else None
    if share is not None and share < MIN_GAP_SHARE:
        return None
    return gap, share


#: The most lines of the chosen count sessions one read takes; live has a few hundred a day (1,124
#: at most in 90 days, 15 Dec 2026). A read that reaches it is reported as incomplete rather than
#: judged (chunk 340); only lines of the sessions being judged count toward it (chunk 343).
MAX_COUNT_LINES = 50_000


@dataclass(frozen=True)
class StockRead:
    """The rows read for one kind of finding, and whether the read saw all of them (chunk 340)."""

    rows: list[dict]
    is_complete: bool


async def latest_counts(db: AsyncSession, customer_code: str, since: datetime) -> list[dict]:
    """The latest count session per company, warehouse, item and location since the moment, its lots
    added up (chunk 338), with quantities as plain strings; empty when the read was cut off.

    (A-01-02 of 104568 counted at BRI 10:00 and at LON 10:30) -> both, BRI's and LON's ;
    (K04B of 104562, one session, lots 0 of 7 and 28 of 40) -> one count, 28 of 47, lots 2
    """
    return (await count_read(db, customer_code, since)).rows


async def count_read(db: AsyncSession, customer_code: str, since: datetime) -> StockRead:
    """The latest counts since the moment, as `latest_counts` gives them, and whether all were read.

    (574 lines in the window) -> their counts, complete ; (more than MAX_COUNT_LINES) -> [], incomplete ;
    (K04B lots 8 days before the window and inside it, one session) -> one count of both lots
    """
    # Step 1: Read the lots of each place's latest session in one statement, joined on the full
    # session key in Postgres, so every lot of the session counts however early it was counted and
    # no line of another place or session reaches the cap (chunk 343)
    rows = (await db.execute(_session_lines_query(customer_code, since).limit(MAX_COUNT_LINES + 1))).all()
    # Step 2: A read past the cap judges nothing, because a session cut in two would show a gap
    # that is not there or hide one that is; the caller keeps the open gaps as they were
    if len(rows) > MAX_COUNT_LINES:
        logger.warning("stock.count_read_capped customer=%s lines>%s", customer_code, MAX_COUNT_LINES)
        return StockRead(rows=[], is_complete=False)
    # Step 3: Add up each place's lots, because a location code is a warehouse's own: London's
    # newer count of A-01-02 must not hide Brighton's (chunk 316)
    places: dict[tuple, list] = {}
    for company, warehouse, item, location, count_no, lot, counted, balance, at in rows:
        places.setdefault((company, warehouse, item, location), []).append((at, count_no, lot, counted, balance))
    out = []
    for (company, warehouse, item, location), lines in places.items():
        count = _session_total(lines)
        if count is not None:
            out.append({"item": item, "location": location, "warehouse": warehouse, "company": company, **count})
    # Step 4: Oldest first, so a reader that folds every warehouse together (an old watch with no
    # site) ends on the latest
    out.sort(key=lambda c: c["at"])
    return StockRead(rows=out, is_complete=True)


def _count_filters(f, customer_code: str) -> list:
    """The lines a count read considers: counts with both quantities, a location and an item.

    A count with no location or no item is left out, as before chunk 338, because "recount at None"
    or "Item None" gives the supervisor nowhere to go (chunk 341); one with no warehouse too, because
    a session is found by its warehouse through the session index (none on live, 15 Dec 2026).
    """
    location = f.attributes["Location"].astext
    return [f.customer_code == customer_code, f.method == COUNT_METHOD,
            f.attributes.has_key("CountedQuantity"), f.attributes.has_key("BalanceQuantity"),
            location.is_not(None), location != "", f.item_number.is_not(None), f.item_number != "",
            f.warehouse.is_not(None)]


def _session_lines_query(customer_code: str, since: datetime):
    """The lot lines of each place's latest count session in the window, every lot however early.

    (K04B in session 540 at 08:00 and 541 at 10:00, 541 begun yesterday) -> every line of 541 at K04B
    """
    # Step 1: Each place's latest session inside the window: its count number and latest moment,
    # because only that session says what is in the location now
    w = aliased(AnalyticsFact)
    w_location, w_number = w.attributes["Location"].astext, w.attributes["InventoryNumber"].astext
    grouped = (select(w.company, w.warehouse, w.item_number, w_location.label("location"),
                      func.coalesce(w_number, "").label("number"), func.max(w.event_time).label("at"))
               .where(*_count_filters(w, customer_code), w.event_time >= since)
               # by position, because each JSON key is its own bound parameter and Postgres would not
               # see the select's expression and the group's as the same
               .group_by(*(literal_column(str(n)) for n in range(1, 6)))
               .subquery("grouped"))
    g = grouped.c
    chosen = (select(grouped).distinct(g.company, g.warehouse, g.item_number, g.location)
              .order_by(g.company, g.warehouse, g.item_number, g.location, g.at.desc()).subquery("chosen"))
    c = chosen.c
    # Step 2: Every line of those sessions, matched on the whole key and read through the session
    # index; an older fact without a count number is the lines of its latest moment, so a location is
    # never judged on lines from two different counts
    f = AnalyticsFact
    location, number = f.attributes["Location"].astext, f.attributes["InventoryNumber"].astext
    same_session = or_(and_(c.number != "", number == c.number),
                       and_(c.number == "", func.coalesce(number, "") == "", f.event_time == c.at))
    return (select(f.company, f.warehouse, f.item_number, location, number, f.attributes["LotNumber"].astext,
                   f.attributes["CountedQuantity"].astext, f.attributes["BalanceQuantity"].astext, f.event_time)
            .join(chosen, and_(f.warehouse == c.warehouse, f.item_number == c.item_number,
                               location == c.location, f.company.is_not_distinct_from(c.company), same_session))
            .where(*_count_filters(f, customer_code)))


def _session_total(lines: list[tuple]) -> dict | None:
    """The latest session of one place, its lots added up; None when a quantity is not a number.

    >>> from datetime import datetime as d
    >>> _session_total([(d(2026, 12, 14, 12), "541", "L1", "0", "7"), (d(2026, 12, 14, 12), "541", "L2", "28", "40"),
    ...                 (d(2026, 12, 12, 12), "540", "L1", "7", "21")])["counted"]
    '28'
    """
    latest = max(lines, key=lambda line: line[0])
    # Step 1: The session is the latest line's count number; without one (older facts) it is the
    # latest moment, so a location is never judged on lines from two different counts
    if latest[1]:
        session = [line for line in lines if line[1] == latest[1]]
    else:
        session = [line for line in lines if not line[1] and line[0] == latest[0]]
    # Step 2: One line per lot, the later one, because a lot recounted within the session
    # replaces its first count rather than adding to it
    by_lot: dict = {}
    for line in sorted(session, key=lambda line: line[0]):
        by_lot[line[2] or ""] = line
    counted = [_dec(line[3]) for line in by_lot.values()]
    balance = [_dec(line[4]) for line in by_lot.values()]
    if any(v is None for v in counted + balance):
        return None
    return {"counted": plain(sum(counted, Decimal(0))), "balance": plain(sum(balance, Decimal(0))),
            "at": max(line[0] for line in by_lot.values()), "lots": len(by_lot)}


def count_key(count: dict) -> str:
    """The dedup key of a count finding: one per item, location and warehouse (chunk 316).

    >>> count_key({"item": "104568", "location": "A-01-02", "warehouse": "BRI"})
    'count:104568:A-01-02:BRI'
    >>> count_key({"item": "104568", "location": "A-01-02", "warehouse": None})
    'count:104568:A-01-02'
    """
    base = f"count:{count['item']}:{count['location']}"
    return f"{base}:{count['warehouse']}" if count.get("warehouse") else base


async def chronic_shorts(db: AsyncSession, customer_code: str, now: datetime, *,
                         min_releases: int = CHRONIC_RELEASES) -> StockRead:
    """Every item short on at least CHRONIC_RELEASES releases in the last 7 days, worst first, and
    whether the read saw every item.

    (23 items, read whole) -> 23 rows, complete ; (cut at 500) -> the worst 500, incomplete ;
    (read fails) -> [], incomplete
    """
    # Step 1: Read the items short this week, worst first; a failed read is incomplete, not empty,
    # otherwise every open release short would be cleared at once
    try:
        result = await aggregate_releases(db, {
            "start": (now - timedelta(days=7)).isoformat(), "end": now.isoformat(), "where": [f"shortfall<-{SHORT_TOLERANCE}"],
            "group_by": ITEM_GROUP, "sort": "rows", "limit": CHRONIC_READ_LIMIT}, customer_code)
    except (UnknownSettlement, ReadProblem):
        logger.warning("stock.release_read_failed customer=%s", customer_code)
        return StockRead(rows=[], is_complete=False)
    # Step 2: Keep the items at or above the medium band; the rows read are whole per item, so they
    # are judged even when the list was cut, and the cut is reported so the rest stay open
    out = []
    for row in result.get("rows") or []:
        dims = row.get("dimensions") or []
        releases = int(row.get("rows") or 0)
        if releases >= min_releases and dims:
            units = -(_dec(row.get("shortfall")) or Decimal(0))
            out.append({"item": str(dims[0]), "description": str(dims[1]) if len(dims) > 1 and dims[1] else "",
                        "warehouse": str(dims[2]) if len(dims) > 2 and dims[2] else None,
                        "company": str(dims[3]) if len(dims) > 3 and dims[3] else None,
                        "releases": releases, "units_short": units})
    return StockRead(rows=out, is_complete=not result.get("truncated"))


def recount_advice(name: str | None, location: str, *, item: str = "") -> str:
    """What to do about a count gap: recount first, and correct only what the recount confirms,
    because a count found a difference, it did not prove the balance wrong (chunk 325).

    >>> recount_advice("Peach", "C02A")
    'Recount Peach at C02A. Request a stock correction only if the recount confirms the gap.'
    >>> recount_advice(None, "C02A", item="102014")
    'Recount item 102014 at C02A. Request a stock correction only if the recount confirms the gap.'
    >>> recount_advice("PEAR CONFERENCE", "H02B")[:31]
    'Recount Pear conference at H02B'
    """
    # Step 1: Name the item as the page does, in sentence case, because the WMS descriptions are
    # in capitals and the advice is shown word for word under the page's own sentence-case names
    what = (name[:1].upper() + name[1:].lower() if name and name.isupper() else name) or f"item {item}"
    return f"Recount {what} at {location}. Request a stock correction only if the recount confirms the gap."


async def descriptions_of(db: AsyncSession, customer_code: str, items: set[str], at: datetime) -> dict[str, str]:
    """The item descriptions the lookups know, by item number; items without one are absent.

    (items {"104568", "999"}, lookup knows 104568 = Ginger) -> {"104568": "Ginger"}
    """
    if not items:
        return {}
    resolver = await lookup_store.resolver(db, customer_code, {DESCRIPTION_LOOKUP: items},
                                           attributes=[(DESCRIPTION_LOOKUP, DESCRIPTION_ATTRIBUTE)])
    out = {}
    for item in items:
        value = resolver.value(DESCRIPTION_LOOKUP, item, DESCRIPTION_ATTRIBUTE, at)
        if value:
            out[item] = value
    return out


async def units_of(db: AsyncSession, customer_code: str, counts: list[dict], at: datetime) -> dict[tuple, str]:
    """The basic unit of each counted item, by (company, item); items without a known unit are absent.

    (counts of 104568 at 915 and at 920, lookup knows 915's 104568 = KG) -> {("915", "104568"): "KG"}
    """
    out: dict[tuple, str] = {}
    by_company: dict[str | None, set[str]] = {}
    for c in counts:
        by_company.setdefault(c["company"], set()).add(str(c["item"]))
    # Step 1: Ask per company, because an item number is a company's own and another company's
    # unit for the same number would judge the gap in the wrong unit (chunk 292)
    for company, items in by_company.items():
        resolver = await lookup_store.resolver(db, customer_code, {DESCRIPTION_LOOKUP: items},
                                               attributes=[(DESCRIPTION_LOOKUP, UNIT_ATTRIBUTE)],
                                               company=company)
        for item in items:
            unit = resolver.value(DESCRIPTION_LOOKUP, item, UNIT_ATTRIBUTE, at)
            if unit:
                out[(company, item)] = unit.strip().upper()
    return out


async def run(db: AsyncSession, customer_code: str, now: datetime, tz: ZoneInfo, *,
              settings: level_settings.Settings | None = None) -> Findings:
    """The stock agent's findings: count gaps and items short on several releases, each judged by
    its site's and item's own settings (chunk 336), with what the rules hid and why.

    (BRI KG set to 25 / 5, Agria 15 kg short at BRI and LON) -> medium at BRI, high at LON ;
    (lemon 13 of 1,353) -> not raised, listed "1.0% of the balance, under 2%"
    """
    findings: list[Finding] = []
    hidden: list[not_raised.Hidden] = []
    incomplete: set[str] = set()
    settings = settings or {}
    # Step 1: Count variances, from the latest count per warehouse, item and location in the last
    # day, one finding per warehouse so Brighton's and London's gaps at the same location code
    # keep a row each; the items are named in words where the description lookup knows them,
    # because a supervisor reads "Ginger (104568)" and not a number. A cut-off read is reported,
    # so the store keeps the open gaps rather than clearing them (chunk 340)
    read = await count_read(db, customer_code, now - timedelta(hours=LOOKBACK_HOURS))
    if not read.is_complete:
        incomplete.add("count_gap")
    counts = read.rows
    names = await descriptions_of(db, customer_code, {str(c["item"]) for c in counts}, now)
    # Step 2: Level each gap in the item's own unit (chunk 335), because 2 kg of loose apples
    # and 2 missing cases are not the same problem; a gap the rule calls noise or dust is skipped
    units = await units_of(db, customer_code, counts, now)
    for c in counts:
        counted, balance = _dec(c["counted"]), _dec(c["balance"])
        if counted is None or balance is None:
            continue
        unit = units.get((c["company"], str(c["item"])))
        rules = levels.rules_for(settings, c["warehouse"], str(c["item"]), unit)
        judged = levels.judge_count(counted, balance, unit, rules)
        gap = counted - balance
        share = (abs(gap) / balance) if balance > 0 else None
        if judged.severity is None:
            # what the rules hid is listed with why, except rounding dust, which is not stock
            if abs(gap) >= levels.DUST:
                hidden.append(_hidden_count(c, names.get(str(c["item"])), counted, balance, unit, share, judged, rules))
            continue
        level = judged.level
        empty = counted == 0 and balance > 0
        when = c["at"].astimezone(tz).strftime("%H:%M")
        about = kinds.about_item(str(c["item"]), names.get(str(c["item"])), where=c["location"])
        size = levels.amount(abs(gap), unit)
        findings.append(Finding(
            dedup_key=count_key(c),
            severity=level.severity,
            title=(f"{about['label']} at {c['location']} counted empty, system has {plain(balance)}" if empty
                   else f"{about['label']} at {c['location']}: counted {plain(counted)}, system {plain(balance)}"),
            evidence=f"Quick Stock Count at {when} · {size} {'over' if gap > 0 else 'short'}"
                     + (f" · {share * 100:.0f}% of the balance" if share is not None else ""),
            impact="Picks from this location will be short until the balance is corrected"
                   if gap < 0 else "More stock here than the system knows; a pick may be sent elsewhere",
            recommended=recount_advice(names.get(str(c["item"])), c["location"], item=str(c["item"])),
            site_id=c["warehouse"], company=c["company"],
            # chunk 321: the figures the words are made of, so a page can draw "counted 54,
            # system 33" and a signed "+21" from fields instead of reading the sentence back;
            # chunk 335 adds the unit they are in and the sentence that explains the level
            source={"kind": "count", "item": c["item"], "location": c["location"],
                    "counted": plain(counted), "balance": plain(balance), "gap": plain(gap),
                    "share": None if share is None else plain(share), "empty": empty,
                    "unit": unit, "level_reason": level.reason, "lots": c.get("lots", 1),
                    # chunk 336: the share the level was judged on, beside the rule ("10.5 kg, 5.4% of
                    # the balance, high needs 2%"), and where each number came from
                    "share_text": judged.share_text, "rule_from": dict(rules.sources)},
            kind="count_gap", about=about,
        ))
    # Step 3: Items short on several releases this week, levelled by how many releases, because
    # an item short on 26 of them is not the same problem as one short on 3; a cut or failed read
    # is reported like the count read's
    shorts = await chronic_shorts(db, customer_code, now, min_releases=_fewest_releases(settings))
    if not shorts.is_complete:
        incomplete.add("chronic_short")
    for s in shorts.rows:
        rules = levels.rules_for(settings, s["warehouse"], str(s["item"]), None)
        judged = levels.judge_release(s["releases"], rules)
        if judged.severity is None:
            if s["releases"] >= levels.NOT_RAISED_FROM_RELEASES:
                hidden.append(not_raised.Hidden(
                    kind="chronic_short", site_id=s["warehouse"], item=str(s["item"]), location=None,
                    reason=judged.reason, nearness=min(1.0, s["releases"] / rules.release_bands[1]),
                    figures={"name": s["description"] or None, "releases": s["releases"],
                             "units_short": plain(s["units_short"])}))
            continue
        level = judged.level
        label = f"{s['description']} ({s['item']})" if s["description"] else f"Item {s['item']}"
        findings.append(Finding(
            dedup_key=f"chronic:{s['item']}:{s['warehouse'] or 'all'}",
            severity=level.severity,
            title=f"{label} short on {s['releases']} releases this week",
            evidence=f"{plain(s['units_short'])} units short over 7 days",
            site_id=s["warehouse"], company=s["company"],
            impact="Customers on tomorrow's releases of this item are likely to be short again",
            recommended="Check the stock and the replenishment of this item before tomorrow's picks",
            # chunk 321: as above. "Releases this week" and "last short" would each need another
            # read, so they are not here; the page says "short on 26 releases" without a total.
            source={"kind": "item", "item": s["item"], "releases": s["releases"],
                    "units_short": plain(s["units_short"]), "level_reason": level.reason},
            kind="chronic_short", about=kinds.about_item(str(s["item"]), s["description"] or None),
        ))
    return Findings(findings, incomplete=incomplete, not_raised=hidden)


def _fewest_releases(settings: level_settings.Settings) -> int:
    """The fewest releases short the release read must keep: the Not raised list's floor, or a
    lower medium limit a site or an item set.

    >>> _fewest_releases({}), _fewest_releases({("BRI", "400200"): {"release.medium": Decimal("2")}})
    (3, 2)
    """
    mediums = [int(v["release.medium"]) for v in settings.values() if "release.medium" in v]
    return min([levels.NOT_RAISED_FROM_RELEASES, *mediums])


def _hidden_count(c: dict, name: str | None, counted: Decimal, balance: Decimal, unit: str | None,
                  share: Decimal | None, judged: levels.Judgement, rules: levels.LevelRules) -> not_raised.Hidden:
    """A count gap the rules hid, with how near the line it was: its share of the high share rule,
    or its size against the fewest units when there is no balance to share."""
    size = abs(counted - balance)
    nearness = float(share / rules.high_share) if share is not None and rules.high_share else \
        float(size / rules.gap_units) if rules.gap_units else 0.0
    return not_raised.Hidden(
        kind="count_gap", site_id=c["warehouse"], item=str(c["item"]), location=c["location"],
        reason=judged.reason, nearness=min(1.0, nearness),
        figures={"name": name, "counted": plain(counted), "balance": plain(balance), "gap": plain(counted - balance),
                 "unit": unit, "share": None if share is None else plain(share)})

