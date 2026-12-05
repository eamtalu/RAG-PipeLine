"""Chunk 293 (v2 phase 2, web stage): the web log explorer, its search and its assistant read
inside the enabled company of the selected data space.

The log explorer showed every raw call and line of a data space. The web app has no sign-in, so
anyone who can open it saw calls of every company and the calls that name none (server checks,
token calls, sign-ins that could not be tagged). Owner's decision, 5 Dec 2026: the explorer and
its search are limited to the enabled company, and a call or line that names no company is not
shown in the unsigned-in web app at all. Made-up company numbers on purpose.

Pinned here
-----------
    wiring    the five read routes take their session from `get_company_session`; the routes
              that ingest, regroup and delete keep the plain session
    calls     the list, the day view and one call by id show the enabled company's calls only;
              another company's call, or one with no company, is "not found" by id
    lines     the line search returns the lines of the enabled company's calls only; a line of
              no call is not returned
    as before a data space with no company recorded shows every call and line
    closed    with companies recorded and none enabled nothing is shown
    assistant the log assistant's tools read through the same scope
"""
from contextlib import asynccontextmanager

import pytest
from fastapi import HTTPException

from app.api import deps
from app.api.v1 import logs as logs_api
from app.config.database import async_session, get_session
from app.persistence.models.tenant_company import NOT_CONFIGURED, TenantCompany
from app.services import scoped_data
from app.services.logspace_agent import namespaces as logspace
from tests.company_fixtures import enabled_company
from tests.test_log_lines_scope_chunk236 import CC, _now, _plant, clean  # noqa: F401

READ_ROUTES = (("/entries", "GET"), ("/transactions", "GET"), ("/transactions/view", "GET"),
               ("/transactions/{transaction_id}/view", "GET"), ("/transactions/{transaction_id}", "GET"))
PLAIN_ROUTES = (("/ingest", "POST"), ("/scan", "POST"), ("/data", "DELETE"), ("/regroup/status", "GET"))
NO_PENDING = {"pending": False}


def _sessions(path: str, method: str) -> set:
    route = next(r for r in logs_api.router.routes
                 if r.path == logs_api.router.prefix + path and method in r.methods)
    found: set = set()

    def walk(dependant) -> None:
        for d in dependant.dependencies:
            if d.call in (deps.get_company_session, get_session):
                found.add(d.call)
            if d.call is not deps.get_company_session:
                walk(d)
    walk(route.dependant)
    return found


@pytest.mark.parametrize("path, method", READ_ROUTES)
def test_a_read_route_takes_the_company_session(path, method):
    assert deps.get_company_session in _sessions(path, method), (path, method)


@pytest.mark.parametrize("path, method", PLAIN_ROUTES)
def test_an_operating_route_keeps_the_plain_session(path, method):
    assert deps.get_company_session not in _sessions(path, method), (path, method)


async def _companies(*enabled: str, recorded: tuple[str, ...] = ()) -> None:
    async with async_session() as db:
        db.add_all([enabled_company(CC, company) for company in enabled])
        db.add_all([TenantCompany(customer_code=CC, company=company, state=NOT_CONFIGURED,
                                  first_seen_at=_now(), last_seen_at=_now()) for company in recorded])
        await db.commit()


@asynccontextmanager
async def _web_session():
    async with async_session() as db:
        async for limited in deps.get_company_session(customer=CC, db=db):
            yield limited


async def _plant_three() -> dict[str, object]:
    """A call of 701, one of 702, one that names no company, and a line that belongs to no call."""
    return {"701": await _plant("701", "AAA", ["mine one", "mine two"]),
            "702": await _plant("702", "AAA", ["theirs"], minutes=1),
            "none": await _plant(None, None, ["no company"], minutes=2),
            "loose": await _plant("701", "AAA", ["loose line"], minutes=3, is_assigned=False)}


async def _calls(db) -> list[str | None]:
    out = await logs_api.list_transactions(
        customer=CC, db=db, pending=NO_PENDING, user=None, date=None, status=None, method=None,
        transaction_name=None, transaction_type=None, warehouse=None, delivery_number=None, item_number=None,
        order_number=None, reqid=None, time_from=None, time_to=None, limit=50, offset=0)
    return sorted(str(t["company"]) for t in out["transactions"])


async def _lines(db) -> list[str]:
    out = await logs_api.list_entries(
        customer=CC, db=db, job_id=None, entry_type=None, level=None, mi_program=None, source_file=None,
        q=None, time_from=None, time_to=None, limit=100, offset=0)
    return sorted(e["message"] for e in out["entries"])


async def test_the_explorer_shows_the_enabled_companys_calls_and_lines_only():
    await _companies("701", recorded=("702",))
    ids = await _plant_three()
    async with _web_session() as db:
        # the fourth call is 701's too; its line was never joined to it
        assert await _calls(db) == ["701", "701"]
        assert await _lines(db) == ["mine one", "mine two"]
        mine = await logs_api.get_transaction(ids["701"], customer=CC, db=db, pending=NO_PENDING)
        assert [s["message"] for s in mine["timeline"]] == ["mine one", "mine two"]
        for other in ("702", "none"):
            with pytest.raises(HTTPException) as refused:
                await logs_api.get_transaction(ids[other], customer=CC, db=db, pending=NO_PENDING)
            assert refused.value.status_code == 404
        day = await logs_api.view_transactions(
            customer=CC, db=db, pending=NO_PENDING, date=_now().date(), limit=100, offset=0, user=None,
            hour=None, status=None, order_number=None, item_number=None, verbose=True, reqid=None)
        # the gate every read route shares still works on the limited session
        assert "pending" in await logs_api.read_pending_state(customer=CC, db=db, finalize=False)
    assert day.headers["X-Data-Company"] == "701" and day.headers["X-Data-Scope-Note"] == ""
    text = day.body.decode() if hasattr(day, "body") else day
    assert "mine one" in text and "theirs" not in text and "no company" not in text


async def test_a_space_with_no_company_recorded_shows_every_call_and_line_as_before():
    await _plant_three()
    async with _web_session() as db:
        assert await _calls(db) == ["701", "701", "702", "None"]
        assert await _lines(db) == ["loose line", "mine one", "mine two", "no company", "theirs"]


async def test_with_no_company_enabled_the_explorer_shows_nothing():
    await _companies(recorded=("701", "702"))
    await _plant_three()
    async with _web_session() as db:
        assert await _calls(db) == [] and await _lines(db) == []
        day = await logs_api.view_transactions(
            customer=CC, db=db, pending=NO_PENDING, date=_now().date(), limit=100, offset=0, user=None,
            hour=None, status=None, order_number=None, item_number=None, verbose=False, reqid=None)
    assert "no company is enabled" in day.headers["X-Data-Scope-Note"] and day.headers["X-Data-Company"] == ""


async def test_the_log_assistants_tools_read_through_the_requests_scope(monkeypatch):
    await _companies("701", recorded=("702",))
    seen = []

    async def spying(name, args, db, tenant, **_):
        seen.append(scoped_data.company_of(db))
        return "{}"

    monkeypatch.setattr(logspace, "run_logspace_tool", spying)

    class Context:
        tenant, tz_name, today, public_base_url = CC, "Europe/London", _now().date(), ""

    class Request:
        scope = {}
        data_scope = None

    async with async_session() as db:
        Request.data_scope = await scoped_data.space_scope(db, CC)
    await logspace.logspace_namespace().runner(Context(), Request(), "count_records", {})
    Request.data_scope = None
    await logspace.logspace_namespace().runner(Context(), Request(), "count_records", {})
    assert seen == ["701", None]
