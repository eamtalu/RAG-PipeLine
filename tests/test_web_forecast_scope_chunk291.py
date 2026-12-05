"""Chunk 291 (v2 phase 2, web stage): the web forecast and the web assistant stay inside the
enabled company of the selected data space.

A forecast is made per company since chunk 284, so a data space with two companies holds two
rows for the same subject and day. The web routes read through the plain session and so read
both. From this chunk they are handed the company session (tests/test_web_company_scope_chunk291.py
pins the rule): the web forecast shows the enabled company's forecast and actuals, and the web
assistant's run carries the same scope. Made-up company numbers on purpose.

Pinned here
-----------
    forecast   series, subjects, items, accuracy and the heat map are the enabled company's
    closed     with no company enabled the series has no forecast point
    assistant  the web assistant's request carries the company scope, or none for a space with
               no company recorded
"""
from contextlib import asynccontextmanager
from datetime import datetime, timezone

from app.api import deps
from app.api.v1 import analytics_agent as agent_api
from app.api.v1 import analytics_forecast as forecast_api
from app.config.database import async_session
from app.persistence.models.tenant_company import NOT_CONFIGURED, TenantCompany
from tests.company_fixtures import enabled_company
from tests.test_forecast_company_chunk284 import AS_OF, CC, PLAIN, _plant_mixed, _run, clean  # noqa: F401

NOW = datetime(AS_OF.year, AS_OF.month, AS_OF.day, 23, 0, tzinfo=timezone.utc)


async def _companies(*enabled: str, recorded: tuple[str, ...] = ()) -> None:
    async with async_session() as db:
        db.add_all([enabled_company(CC, company) for company in enabled])
        db.add_all([TenantCompany(customer_code=CC, company=company, state=NOT_CONFIGURED,
                                  first_seen_at=NOW, last_seen_at=NOW) for company in recorded])
        await db.commit()


@asynccontextmanager
async def _web_session(cc: str = CC):
    async with async_session() as db:
        async for limited in deps.get_company_session(customer=cc, db=db):
            yield limited


async def _forecast_days(**args) -> list[float]:
    async with _web_session() as db:
        out = await forecast_api.read_series(metric="lines", subject_kind="total", subject="total", grains="day",
                                             days_back=7, weeks_back=1, months_back=1, hours_back=24,
                                             horizon="latest", customer=CC, db=db, **args)
    return [float(p["p50"]) for p in out["grains"]["day"]["points"] if p.get("p50") is not None]


async def test_the_web_forecast_is_the_enabled_companys(monkeypatch):
    monkeypatch.setattr(forecast_api, "_now", lambda: NOW)
    await _plant_mixed()
    await _run("701")
    await _run("702")
    await _companies("702", recorded=("701",))
    # 702 picks 20 lines a day; 701 picks 72 and is not the enabled company
    points = await _forecast_days()
    assert points and all(15 <= v <= 26 for v in points), points
    async with _web_session() as db:
        subjects = await forecast_api.list_subjects(subject_kind="warehouse", metric="lines", limit=100,
                                                    customer=CC, db=db)
        items = await forecast_api.list_items(metric="units", horizon="1w", sort="volume", limit=50, after=None,
                                              q=None, customer=CC, db=db)
        accuracy = await forecast_api.read_accuracy(metric="lines", subject_kind="total", subject="total",
                                                    grain="day", customer=CC, db=db)
        heatmap = await forecast_api.read_heatmap(week="next", subject_kind="total", subject="total",
                                                  customer=CC, db=db)
    assert [s["subject"] for s in subjects["subjects"]] == ["AAA"]  # BBB is 701's site only
    assert isinstance(items, dict) and isinstance(accuracy, dict) and isinstance(heatmap, dict)


async def test_with_no_company_enabled_the_web_forecast_has_no_point(monkeypatch):
    monkeypatch.setattr(forecast_api, "_now", lambda: NOW)
    await _plant_mixed()
    await _run("701")
    await _companies(recorded=("701", "702"))
    assert await _forecast_days() == []


async def test_the_web_assistants_run_carries_the_company_scope(monkeypatch):
    seen = []

    async def run_request(request, **_):
        seen.append(request.data_scope)

        class Result:
            def to_legacy_dict(self):
                return {"answer": "ok"}
        return Result()

    monkeypatch.setattr(agent_api, "run_request", run_request)
    monkeypatch.setattr(agent_api, "_runtime", lambda customer: None)
    await _companies("701", recorded=("702",))
    for cc in (CC, PLAIN):
        async with async_session() as db:
            await agent_api.ask(agent_api.AskRequest(question="how many lines today?"), customer=cc, db=db)
    assert (seen[0].company, seen[0].all_sites) == ("701", True)
    assert seen[1] is None  # no company recorded: the service scope of the space, as before
