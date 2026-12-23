"""The delivery performance report: how the window's closed deliveries went, per route (chunk 422).

The rules (owner, 22 and 23 Dec 2026, Q2 a and Q1 c): each closed delivery takes the at-risk
rules' plain word (`analytics_at_risk.model.category_for`, `delivery_store.category_expr`), with
the site's own held allowance:

- fine: on the van before the route's usual ready time plus the site's held allowance;
- held: on the van and complete, but late (loaded or picked late, or its last load the allowance
  or more past the usual ready time);
- missed: the van went without it (never loaded, or lines never confirmed);
- unknown: the board lost sight of it before it closed; left out of both figures and counted.

Two figures over the judged deliveries (fine + held + missed):

- on time = fine / judged;
- went = (fine + held) / judged.

The last load scan stands in for the departure (the last pick on a route without loading).
Example: Brighton's week of 104 fine, 25 held and 14 missed, with 3 unknown, reads on time 72.7%
and went 90.2%, 3 unknown beside them. A window with nothing judged has no figures, never 100%.

The read is one grouped query per place inside one read-only snapshot with the caller's scope, so
the counts always add up and a company's history under another company's warehouse code never
counts.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Mapping
from decimal import Decimal

from sqlalchemy import and_, func, select

from app.config.database import async_session
from app.persistence.models.analytics_at_risk import AnalyticsAtRiskDelivery
from app.services.analytics_at_risk import delivery_store, settings_store
from app.services.report_builders.fill_rate import _strict, distinct_places
from app.services.report_builders.snapshot import site_places, snapshot_like

#: the at-risk words a judged delivery can take, and the one left out of both figures
JUDGED = ("fine", "held", "missed")
UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True)
class RouteFigures:
    """One route's closed deliveries and its two figures."""

    route: str | None
    #: the place of the route: a route code is a site's own, so Brighton's R1 and London's R1
    #: are two routes (review of chunk 422)
    warehouse: str | None
    company: str | None
    fine: int
    held: int
    missed: int
    unknown: int

    @property
    def judged(self) -> int:
        return self.fine + self.held + self.missed

    def to_record(self) -> dict:
        """The route's counts; its rates are worked out from them where shown, so a metric
        resolved for one figure never carries the other's (review of chunk 422)."""
        return {"route": self.route, "warehouse": self.warehouse, "company": self.company,
                "fine": self.fine, "held": self.held, "missed": self.missed,
                "unknown": self.unknown}


@dataclass(frozen=True, slots=True)
class DeliveryPerformanceReport:
    """One window's delivery performance with the counts behind it, per route."""

    site_id: str | None
    start: date
    end: date
    routes: tuple[RouteFigures, ...]

    @property
    def fine(self) -> int:
        return sum(r.fine for r in self.routes)

    @property
    def held(self) -> int:
        return sum(r.held for r in self.routes)

    @property
    def missed(self) -> int:
        return sum(r.missed for r in self.routes)

    @property
    def unknown(self) -> int:
        return sum(r.unknown for r in self.routes)

    def to_record(self) -> dict:
        """The report as plain JSON data, for a page row, a tool result or a workflow step."""
        on_time, went = rates(fine=self.fine, held=self.held, missed=self.missed)
        return {"site_id": self.site_id, "window": {"start": str(self.start), "end": str(self.end)},
                "fine": self.fine, "held": self.held, "missed": self.missed,
                "unknown": self.unknown, "judged": self.fine + self.held + self.missed,
                "on_time_rate": on_time, "went_rate": went,
                "routes": [r.to_record() for r in sorted(self.routes, key=_worst_first)]}


def band_of(report: DeliveryPerformanceReport) -> dict:
    """A page band's figures: the counts, both rates and the route that most needs a look, if
    any route had a delivery held or missed (chunk 422 part 2, owner Q3 a).

    (BRI today: fine 2, held 1, missed 1, unknown 1; BRI01 held 1 missed 1) -> {..., "on_time_rate":
    0.5, "went_rate": 0.75, "worst_route": {"route": "BRI01", "warehouse": "BRI", "held": 1,
    "missed": 1}} ; (every route on time) -> worst_route None
    """
    record = report.to_record()
    worst = next((r for r in record["routes"] if r["held"] + r["missed"] > 0), None)
    return {**{key: record[key] for key in ("fine", "held", "missed", "unknown", "judged",
                                            "on_time_rate", "went_rate")},
            "worst_route": None if worst is None else {
                "route": worst["route"], "warehouse": worst["warehouse"],
                "held": worst["held"], "missed": worst["missed"]}}


def rates(*, fine: int, held: int, missed: int) -> tuple[float | None, float | None]:
    """The share on time and the share that went; None when nothing was judged.

    >>> rates(fine=104, held=25, missed=14)
    (0.7272727272727273, 0.9020979020979021)
    >>> rates(fine=0, held=0, missed=0)
    (None, None)
    >>> rates(fine=9999, held=0, missed=1)[0] < 1.0
    True
    """
    judged = fine + held + missed
    if judged <= 0:
        return None, None
    return (_strict(Decimal(fine) / judged), _strict(Decimal(fine + held) / judged))


def _worst_first(route: RouteFigures) -> tuple:
    """Routes with the most deliveries that did not go on time first, then by name.

    (BRI01 11 of 19 not on time, BRI04 2 of 20) -> BRI01 before BRI04
    """
    return (-(route.held + route.missed), str(route.warehouse or ""), str(route.route or ""))


async def read_in(db, customer_code: str, *, start: date, end: date,
                  site_id: str | None = None) -> DeliveryPerformanceReport:
    """The report of [start, end] departure days read with the caller's data scope in a snapshot
    of its own (the Deliveries page, Home).

    (a 701 session, BRI, last week) -> 701's Brighton deliveries ; (no site) -> every site
    """
    places = await site_places(db, customer_code, site_id)
    async with snapshot_like(db) as snapshot:
        return await _report(snapshot, customer_code, start=start, end=end, site_id=site_id,
                             places=distinct_places(places))


async def read_windows_in(db, customer_code: str, *, windows: Mapping[str, tuple[date, date]],
                          site_id: str | None = None) -> dict[str, DeliveryPerformanceReport]:
    """Several windows' reports from one snapshot and one read, for a page that shows them side
    by side (the Deliveries band). (BRI, today, yesterday, the week) -> three reports"""
    places = await site_places(db, customer_code, site_id)
    async with snapshot_like(db) as snapshot:
        return await _reports(snapshot, customer_code, windows=windows, site_id=site_id,
                              places=distinct_places(places))


async def build(customer_code: str, *, start: date, end: date, site_id: str | None = None,
                places: tuple[tuple[str | None, str], ...] | None = None,
                session_factory=async_session) -> DeliveryPerformanceReport:
    """The report for a governed read: the scope's (company, warehouse) pairs, in a session from
    the caller's factory (the person's scoped reader), at REPEATABLE READ.

    (tmp-live, BRI, ((701, BRI),), 21-27 Dec) -> company 701's Brighton deliveries only
    """
    if places is None:
        places = ((None, site_id),) if site_id else ((None, None),)
    async with session_factory() as db:
        await db.connection(execution_options={"isolation_level": "REPEATABLE READ",
                                               "postgresql_readonly": True})
        return await _report(db, customer_code, start=start, end=end, site_id=site_id,
                             places=distinct_places(places))


async def _report(db, customer_code: str, *, start: date, end: date, site_id: str | None,
                  places) -> DeliveryPerformanceReport:
    """The report of one window read inside the caller's snapshot."""
    reports = await _reports(db, customer_code, windows={"window": (start, end)},
                             site_id=site_id, places=places)
    return reports["window"]


async def _reports(db, customer_code: str, *, windows: Mapping[str, tuple[date, date]],
                   site_id: str | None, places) -> dict[str, DeliveryPerformanceReport]:
    """Each named window's report from one grouped read, inside the caller's snapshot, so today
    never disagrees with the week it is part of and two weeks compared are judged by the same
    held allowance (review of chunk 422 part 2). A window of dates holds its departure days,
    both ends included; a window of instants holds the departures in [start, end).

    ({"today": (21 Dec, 21 Dec), "week": (15 Dec, 21 Dec)}) -> {"today": ..., "week": ...} ;
    ({"cur": (16 Dec 15:00, 23 Dec 15:00), "prev": (9 Dec 15:00, 16 Dec 15:00)}) -> two reports,
    a departure at 16 Dec 16:00 in "cur" only
    """
    # Step 1: The site's own held allowance, because "held" means late by at least that much
    # and the at-risk board judges with the same setting.
    held_after = timedelta(minutes=(await settings_store.effective(db, customer_code)).held_after_min)
    category = delivery_store.category_expr(held_after).label("category")
    d = AnalyticsAtRiskDelivery
    # a window of instants reads the days around it, because a departure's day is its local
    # day; the instants then cut it exactly
    first = min(_day_of(start) - timedelta(days=1 if _is_instant(start) else 0)
                for start, _end in windows.values())
    last = max(_day_of(end) + timedelta(days=1 if _is_instant(end) else 0)
               for _start, end in windows.values())
    names = list(windows)
    tallies = [func.count().filter(_holds_sql(d, *windows[name])).label(f"n{i}")
               for i, name in enumerate(names)]
    counted: list[tuple] = []
    # Step 2: One grouped read per place over every window's days, by route and word, counting
    # each window in SQL over closed deliveries only, so every window is cut from the same rows
    # and the database returns one row per route and word.
    for company, warehouse in places:
        query = (select(d.warehouse, d.company, d.route, category, *tallies)
                 .where(d.customer_code == customer_code, d.status == "closed",
                        d.departure_date >= first, d.departure_date <= last)
                 .group_by(d.warehouse, d.company, d.route, category))
        if warehouse:
            query = query.where(d.warehouse == warehouse)
        if company:
            query = query.where(d.company == company)
        counted.extend((await db.execute(query)).all())
    # Step 3: Each window's figures per route; an open word never appears on a closed row.
    return {name: _report_of(counted, index, site_id=site_id, start=windows[name][0],
                             end=windows[name][1])
            for index, name in enumerate(names)}


def _is_instant(value: date) -> bool:
    """Whether a window end is an instant rather than a day. (datetime) -> True ; (date) -> False"""
    return isinstance(value, datetime)


def _day_of(value: date) -> date:
    """The calendar day of a window end. (21 Dec 15:00Z) -> 21 Dec ; (21 Dec) -> 21 Dec"""
    return value.date() if isinstance(value, datetime) else value


def _holds_sql(d, start: date, end: date):
    """The condition a departure meets to fall in a window: its day for a window of dates, both
    ends included; its instant in [start, end) for a window of instants.
    ((21 Dec, 21 Dec)) -> departure_date in [21 Dec, 21 Dec] ; (15:00, 15:00 next week) -> departure_at"""
    if _is_instant(start):
        return and_(d.departure_at >= start, d.departure_at < end)
    return and_(d.departure_date >= start, d.departure_date <= end)


def _report_of(counted, index: int, *, site_id: str | None, start: date,
               end: date) -> DeliveryPerformanceReport:
    """One window's routes from the grouped rows, by its count column.
    (rows whose n0 holds today's counts, 0) -> today's routes ; (a route with none today) -> left out"""
    counts: dict[tuple, dict[str, int]] = {}
    for row in counted:
        row_warehouse, row_company, route, word = row[:4]
        n = int(row[4 + index])
        if n:
            per_route = counts.setdefault((row_warehouse, row_company, route), {})
            per_route[word] = per_route.get(word, 0) + n
    routes = tuple(RouteFigures(route=route, warehouse=place, company=company,
                                fine=c.get("fine", 0), held=c.get("held", 0),
                                missed=c.get("missed", 0), unknown=c.get(UNKNOWN, 0))
                   for (place, company, route), c in counts.items())
    return DeliveryPerformanceReport(site_id=site_id, start=_day_of(start), end=_day_of(end),
                                     routes=routes)
