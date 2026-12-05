"""Chunk 291 (v2 phase 2, web stage): the web metric and settled-row reads stay inside the
enabled company, and every web route that returns operational figures is wired to the company
session.

The rule and the at-risk routes are pinned in tests/test_web_company_scope_chunk291.py, the
forecast and the assistant in tests/test_web_forecast_scope_chunk291.py. Made-up company numbers
on purpose.

Pinned here
-----------
    wiring   each data route takes its session from `get_company_session`; the routes that
             manage definitions, registries and runs keep the plain session
    metrics  a metric series and a breakdown count the enabled company's rows only
    rows     the settled rows listed and grouped are the enabled company's only
"""
from contextlib import asynccontextmanager
from datetime import timedelta

import pytest

from app.api import deps
from app.api.v1 import analytics as analytics_api
from app.api.v1 import analytics_at_risk, analytics_forecast
from app.config.database import async_session, get_session
from app.services.analytics import consume as n3
from app.services.analytics import settle_reads
from tests import forecast_fixtures as ffx
from tests.company_fixtures import enabled_company
from tests.test_logins_metric_chunk282 import CC, DAY, MIXED, T0, _plant, clean  # noqa: F401

ROWS_CC = "test_c291_rows"

#: (router, path, method) of every web route that returns operational figures.
DATA_ROUTES = (
    *[(analytics_at_risk.router, path, method) for path, method in (
        ("/board", "GET"), ("/deliveries/{delivery_number}/check", "POST"),
        ("/deliveries/{delivery_number}/check", "DELETE"), ("/checks", "GET"), ("/history", "GET"),
        ("/vans", "GET"), ("/accuracy", "GET"), ("/routes", "GET"))],
    *[(analytics_forecast.router, path, "GET") for path in (
        "/series", "/accuracy", "/heatmap", "/items", "/subjects")],
    *[(analytics_api.router, path, method) for path, method in (
        ("/series", "GET"), ("/breakdown", "GET"), ("/metrics/preview", "POST"),
        ("/settlements/{name}/preview", "GET"), ("/settlements/{name}/list", "GET"),
        ("/settlements/{name}/rows", "GET"))],
)
#: Routes that manage runs of every company; they must keep the plain session.
RUN_ROUTES = ((analytics_forecast.router, "/runs", "POST"), (analytics_forecast.router, "/status", "GET"))


def _sessions(router, path: str, method: str) -> set:
    route = next(r for r in router.routes
                 if r.path == router.prefix + path and method in r.methods)
    return {d.call for d in route.dependant.dependencies} & {deps.get_company_session, get_session}


@pytest.mark.parametrize("router, path, method", DATA_ROUTES)
def test_a_data_route_reads_through_the_company_session(router, path, method):
    assert _sessions(router, path, method) == {deps.get_company_session}, (path, method)


@pytest.mark.parametrize("router, path, method", RUN_ROUTES)
def test_a_run_route_keeps_the_plain_session(router, path, method):
    assert _sessions(router, path, method) == {get_session}, (path, method)


@asynccontextmanager
async def _web_session(company: str, cc: str = CC):
    async with async_session() as db:
        db.add(enabled_company(cc, company))
        await db.commit()
    async with async_session() as db:
        async for limited in deps.get_company_session(customer=cc, db=db):
            yield limited


async def test_a_metric_series_and_breakdown_count_the_enabled_companys_rows_only():
    # five good sign-ins of 701, one of 702 and one that names no company, all on one day
    await _plant(*MIXED)
    await n3.consume_tenant(CC)
    window = dict(start=T0 - timedelta(hours=6), end=T0 + timedelta(hours=6))
    async with _web_session("701") as db:
        series = await analytics_api.analytics_series(customer=CC, db=db, metric="logins", measure="logins",
                                                      group_by=None, **window)
        people = await analytics_api.analytics_breakdown(customer=CC, db=db, metric="logins", measure="logins",
                                                         dimension="user_name", top=10, **window)
    assert series["total"] == {"count_value": 5}
    assert [(r["value"], r["count_value"]) for r in people["rows"]] == [("UA", 3), ("UB", 1), ("UC", 1)]


async def test_the_settled_rows_listed_and_grouped_are_the_enabled_companys_only():
    await ffx.wipe(ROWS_CC)
    await ffx.seed_tenant(ROWS_CC)
    try:
        rows = []
        for company, lines in (("701", 60), ("702", 20), (None, 6)):
            rows += ffx.shift_rows(ROWS_CC, T0.replace(tzinfo=None), lines=lines, pickers=3, warehouse="AAA",
                                   company=company)
        await ffx.plant(rows)
        async with _web_session("702", ROWS_CC) as db:
            listed = await settle_reads.listed(db, ROWS_CC, ffx.SETTLEMENT, start=None, end=None, limit=1000)
            grouped = await settle_reads.grouped(db, ROWS_CC, ffx.SETTLEMENT, group_by=["company"], start=None,
                                                 end=None)
        assert len(listed["rows"]) == 20
        assert [(g["dimensions"], g["rows"]) for g in grouped["rows"]] == [(["702"], 20)]
    finally:
        await ffx.wipe(ROWS_CC)
