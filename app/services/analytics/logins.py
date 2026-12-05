"""Logins per person per day, read from the roll-ups of the seeded "logins" metric (chunk 282).

A login is a handheld sign-in (`CheckOperator`) that did not fail; `definition.LOGINS` says so
and the worker folds it like any other metric. This file is the one reader of it for the Teams
side: the sign-ins report of the routine library and `/logins` in Ask. It reads through the
session it is given, so a session limited to a data scope returns that company's and those
sites' logins only, and a login with no place is returned to nobody who has a company scope.
"""

from __future__ import annotations

from datetime import date

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.persistence.models.analytics_metric import AnalyticsMetric
from app.persistence.models.analytics_rollup import AnalyticsDailyRollup
from app.services.analytics import definition as d

#: The one measure of the metric.
MEASURE = d.LOGINS.measures[0].name
#: The most (person, day) cells one read returns: 62 days of 400 people.
MAX_CELLS = 25_000


async def by_person_and_day(db: AsyncSession, customer_code: str, *, first: date, last: date,
                            warehouse: str | None = None) -> dict[tuple[str, date], int]:
    """How many times each person signed in on each day from `first` to `last`, both included;
    at one warehouse when one is named, for a reader who may see more than that site.

    (UA signed in 3 times and UB once on 10 Sep) -> {("UA", 10 Sep): 3, ("UB", 10 Sep): 1} ;
    (warehouse "BBB", where only UC signed in) -> {("UC", 10 Sep): 1} ;
    (a data space whose logins were never folded) -> {}
    """
    # Step 1: Find the tenant's own row of the metric, because roll-up rows are keyed by its id
    # and a data space that was never folded has none
    metric_id = await db.scalar(select(AnalyticsMetric.id).where(
        AnalyticsMetric.customer_code == customer_code, AnalyticsMetric.name == d.LOGINS.name))
    if metric_id is None:
        return {}
    # Step 2: Add the places up per person and day, so a person who signed in at two sites the
    # reader may see is one figure, and a site the reader may not see is never in the sum
    R = AnalyticsDailyRollup
    at_site = [R.warehouse == warehouse] if warehouse else []
    rows = (await db.execute(
        select(R.dim1, R.business_date, func.sum(R.count_value))
        .where(R.customer_code == customer_code, R.definition_id == metric_id,
               R.measure_name == MEASURE, R.business_date >= first, R.business_date <= last,
               *at_site)
        .group_by(R.dim1, R.business_date).limit(MAX_CELLS))).all()
    return {(user, day): int(count) for user, day, count in rows if user and count}
