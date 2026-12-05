"""Chunk 291 (v2 phase 2, web stage): the web API reads operational figures inside the enabled
company of the selected data space.

The standalone web app has no sign-in: the server knows which data space a request names
(`X-Customer-Code`) and nothing about the person. So it cannot limit a request to a person's
sites, and it does not pretend to. What it can enforce is the company: the figures the web app
shows (deliveries at risk, the forecast, metric series and settled rows, the assistant's answers)
are read through a session limited to the data space's one enabled company, every site. Made-up
company numbers on purpose.

Pinned here
-----------
    rule       one enabled company -> that company, every site ; no company recorded -> as
               before ; companies recorded but not exactly one enabled -> nothing is read
    session    the request's own session is limited, so a route needs no second connection
    at risk    the board, history, vans, accuracy, routes and the check ledger show the enabled
               company's deliveries only ; a check lands on the enabled company's delivery
    as before  a data space with no company recorded reads every row, as it did
    closed     with companies recorded and none enabled the board is empty and a check is refused
"""
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone

import pytest
from fastapi import HTTPException

from app.api import deps
from app.api.v1 import analytics_at_risk as at_risk_api
from app.config.database import async_session
from app.persistence.models.tenant_company import NOT_CONFIGURED, TenantCompany
from app.services import scoped_data
from app.services.analytics_at_risk import RULE_VERSION, delivery_store, model, state_store
from tests import at_risk_fixtures as fx
from tests.company_fixtures import enabled_company

CC = "test_c291"
DEP = datetime(2026, 10, 2, 10, 30, tzinfo=timezone.utc)  # 11:30 in London
NOW = DEP - timedelta(minutes=90)
DAY = "2026-10-02"


@pytest.fixture(autouse=True)
async def clean(monkeypatch):
    await fx.wipe(CC)
    await fx.seed_tenant(CC)
    monkeypatch.setattr(at_risk_api, "_now", lambda: NOW)
    yield
    await fx.wipe(CC)


async def _companies(*enabled: str, recorded: tuple[str, ...] = ()) -> None:
    async with async_session() as db:
        db.add_all([enabled_company(CC, company) for company in enabled])
        db.add_all([TenantCompany(customer_code=CC, company=company, state=NOT_CONFIGURED,
                                  first_seen_at=NOW, last_seen_at=NOW) for company in recorded])
        await db.commit()


def _state(number: str, company: str | None, *, picked: int = 5) -> model.DeliveryState:
    return model.DeliveryState(
        delivery_number=number, route="BRI03", customer_name="Shop", customer_number="1", departure_at=DEP,
        lines_expected=5, lines_confirmed=picked, lines_picked=picked, lines_short=0, packages_created=2,
        packages_loaded=0, last_pick_at=DEP - timedelta(hours=4), last_load_at=None, warehouse="AAA", company=company)


async def _plant_deliveries() -> None:
    """The same delivery number under 701 and 702, one more of 702, and one that names no company."""
    async with async_session() as db:
        for company, states in (("701", [_state("D-1", "701", picked=1)]),
                                ("702", [_state("D-1", "702", picked=4), _state("D-2", "702")]),
                                (None, [_state("D-3", None)])):
            await delivery_store.apply(db, CC, states, now=NOW, tz=fx.LONDON,
                                       clock_for=fx.clock_before_departure(60), rule_version=RULE_VERSION,
                                       company=company)
        await state_store.touch(db, CC, last_evaluated_at=NOW, open_rows=4)
        await db.commit()


@asynccontextmanager
async def _web_session():
    """The session a web route is handed for this data space, as the request dependency builds it."""
    async with async_session() as db:
        async for limited in deps.get_company_session(customer=CC, db=db):
            yield limited


def _numbers(board: dict) -> list[tuple[str, int]]:
    return sorted((d["delivery_number"], d["lines"]["picked"]) for d in board["deliveries"])


# ==================================================== 1. the rule


async def test_one_enabled_company_is_the_web_scope_every_site():
    await _companies("701", recorded=("702",))
    async with async_session() as db:
        scope = await scoped_data.space_scope(db, CC)
    assert (scope.company, scope.all_sites, scope.is_closed) == ("701", True, False)


async def test_a_space_with_no_company_recorded_has_no_web_scope_and_reads_as_before():
    async with async_session() as db:
        assert await scoped_data.space_scope(db, CC) is None
    async with _web_session() as db:
        assert not scoped_data.is_limited(db)


async def test_companies_recorded_but_none_enabled_is_a_closed_web_scope():
    await _companies(recorded=("701", "702"))
    async with async_session() as db:
        scope = await scoped_data.space_scope(db, CC)
    assert scope.is_closed and scope.company is None


async def test_the_requests_own_session_is_the_one_that_is_limited():
    await _companies("701")
    async with async_session() as db:
        async for limited in deps.get_company_session(customer=CC, db=db):
            assert limited is db and scoped_data.company_of(db) == "701"


# ==================================================== 2. deliveries at risk


async def test_the_board_shows_the_enabled_companys_deliveries_only():
    await _companies("701", recorded=("702",))
    await _plant_deliveries()
    async with _web_session() as db:
        board = await at_risk_api.read_board(window="today", tier=None, include_closed=False, limit=500,
                                             customer=CC, db=db)
    assert _numbers(board) == [("D-1", 1)]
    assert board["counts"]["open"] == 1
    assert (board["company"], board["scope_note"]) == ("701", "")


async def test_every_at_risk_read_runs_inside_the_company():
    await _companies("701", recorded=("702",))
    await _plant_deliveries()
    async with async_session() as db:
        await delivery_store.close_due(db, CC, {}, now=DEP + timedelta(hours=5), grace=timedelta(0), tz=fx.LONDON)
        await db.commit()
    async with _web_session() as db:
        history = await at_risk_api.read_history(start=DAY, end=DAY, tier=None, checked=None, route=None,
                                                 outcome=None, category=None, transaction=None, delivery=None,
                                                 limit=50, after=None, customer=CC, db=db)
        vans = await at_risk_api.read_vans(start=DAY, end=DAY, customer=CC, db=db)
        accuracy = await at_risk_api.read_accuracy(days=28, customer=CC, db=db)
        routes = await at_risk_api.read_routes(customer=CC, db=db)
        checks = await at_risk_api.read_checks(start=None, end=None, limit=200, after=None, customer=CC, db=db)
        status = await at_risk_api.read_status(customer=CC, db=db)
    assert [d["delivery_number"] for d in history["rows"]] == ["D-1"]
    assert sum(v["deliveries"] for v in vans["vans"]) == 1
    assert isinstance(accuracy, dict) and isinstance(routes, dict) and isinstance(status, dict)
    assert checks["checks"] == []


async def test_a_check_lands_on_the_enabled_companys_delivery():
    await _companies("701", recorded=("702",))
    await _plant_deliveries()
    async with _web_session() as db:
        checked = await at_risk_api.check_delivery("D-1", body={"checked_by": "Sam Lee"}, customer=CC, db=db)
    assert (checked["delivery_number"], checked["lines"]["picked"]) == ("D-1", 1)
    async with _web_session() as db:
        with pytest.raises(HTTPException) as refused:  # 702's delivery is not one the web app may touch
            await at_risk_api.check_delivery("D-2", body={}, customer=CC, db=db)
    assert refused.value.status_code == 404


async def test_a_space_with_no_company_recorded_shows_every_delivery_as_before():
    await _plant_deliveries()
    async with _web_session() as db:
        board = await at_risk_api.read_board(window="today", tier=None, include_closed=False, limit=500,
                                             customer=CC, db=db)
    assert _numbers(board) == [("D-1", 1), ("D-1", 4), ("D-2", 5), ("D-3", 5)]


async def test_with_no_company_enabled_the_board_is_empty_and_a_check_is_refused():
    await _companies(recorded=("701", "702"))
    await _plant_deliveries()
    async with _web_session() as db:
        board = await at_risk_api.read_board(window="today", tier=None, include_closed=False, limit=500,
                                             customer=CC, db=db)
        assert board["deliveries"] == [] and "no company is enabled" in board["scope_note"]
        with pytest.raises(HTTPException) as refused:
            await at_risk_api.check_delivery("D-1", body={}, customer=CC, db=db)
    assert refused.value.status_code == 404
