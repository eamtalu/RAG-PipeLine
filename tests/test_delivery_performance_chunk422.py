"""Chunk 422: the delivery performance report (owner, 22 and 23 Dec 2026, Q2 a and Q1 c).

Each closed delivery takes the at-risk word (fine, held, missed, unknown) with the site's held
allowance; on time = fine of the judged, went = fine and held of the judged; unknown is counted
beside them and in neither figure.
"""

from datetime import date, datetime, timedelta, timezone

import pytest

from app.config.database import async_session
from app.persistence.models.analytics_at_risk import AnalyticsAtRiskSettings
from app.services.report_builders import delivery_performance as dp
from tests import at_risk_fixtures as fx

CC = "delperf422"
DAY = date(2026, 12, 21)
USUAL = fx.local_day(DAY, 7, 0)
DEP = fx.local_day(DAY, 11, 30)


def _delivery(name, route, *, minutes_after_usual=None, outcome="loaded_in_time", warehouse="BRI"):
    last_load = None if minutes_after_usual is None else USUAL + timedelta(minutes=minutes_after_usual)
    row = fx.closed_delivery(CC, name, route=route, departure_at=DEP, last_load_at=last_load,
                             outcome=outcome, usual_ready_at=USUAL)
    row.warehouse = warehouse
    return row


async def _sites(*site_ids: str) -> None:
    """The tenant and its sites, so a site's report reads its own warehouses (review 3 of
    chunk 422: a site the tenant does not have reads nothing)."""
    from app.persistence.models.customer import Customer
    from app.persistence.repositories.site_repository import SiteRepository

    async with async_session() as db:
        from sqlalchemy import select

        if (await db.execute(select(Customer.id).where(Customer.customer_code == CC))).first() is None:
            db.add(Customer(customer_code=CC, name="delivery probe", timezone="Europe/London"))
            await db.flush()
        for site_id in site_ids:
            await SiteRepository(db).upsert(CC, site_id, site_id)
        await db.commit()


@pytest.fixture
async def week():
    await fx.wipe(CC)
    await _sites("BRI", "LON")
    await fx.plant([
        _delivery("f1", "BRI01", minutes_after_usual=-20),               # fine
        _delivery("f2", "BRI04", minutes_after_usual=-5),                # fine
        _delivery("h1", "BRI01", minutes_after_usual=90),                # held: 90 min late, past the default hour
        _delivery("m1", "BRI01", outcome="never_loaded"),                # missed
        _delivery("u1", "BRI04", outcome="unknown"),                     # unknown
        _delivery("l1", "LON02", minutes_after_usual=-30, warehouse="LON"),
    ])
    yield
    await fx.wipe(CC)


async def test_on_time_and_went_over_the_judged_deliveries_with_unknown_beside_them(week):
    async with async_session() as db:
        report = await dp.read_in(db, CC, start=DAY, end=DAY, site_id="BRI")
    record = report.to_record()
    assert (record["fine"], record["held"], record["missed"], record["unknown"]) == (2, 1, 1, 1)
    assert record["on_time_rate"] == pytest.approx(2 / 4)
    assert record["went_rate"] == pytest.approx(3 / 4)
    # the worst route first: BRI01 has 2 of 3 not on time
    assert [r["route"] for r in record["routes"]] == ["BRI01", "BRI04"]


async def test_the_sites_held_allowance_decides_what_is_held(week):
    async with async_session() as db:
        db.add(AnalyticsAtRiskSettings(customer_code=CC, held_after_min=120))
        await db.commit()
        report = await dp.read_in(db, CC, start=DAY, end=DAY, site_id="BRI")
    # 90 minutes late is within a 120-minute allowance: fine, not held
    assert (report.fine, report.held) == (3, 0)


async def test_another_site_or_an_empty_window_has_no_figures_rather_than_100_percent(week):
    async with async_session() as db:
        london = await dp.read_in(db, CC, start=DAY, end=DAY, site_id="LON")
        empty = await dp.read_in(db, CC, start=DAY - timedelta(days=7), end=DAY - timedelta(days=6))
    assert london.to_record()["on_time_rate"] == 1.0
    assert empty.to_record()["on_time_rate"] is None and empty.to_record()["judged"] == 0


# ---- the governed path: the dictionary, the adapter and the weekly review ----

OWNER = "owner-422"
ON_TIME, WENT = "deliveries_on_time_t422", "deliveries_went_t422"
NOW = datetime(2026, 12, 22, 17, 0, tzinfo=timezone.utc)


@pytest.fixture
async def published(week):
    """Deliveries on time and that went, published and mapped to the delivery builder for every
    site of the tenant, which has Brighton."""
    from sqlalchemy import delete

    from app.persistence.models.business_dictionary import (
        DictionaryMapping,
        DictionaryMetric,
        DictionaryRoleGrant,
        DictionarySource,
        DictionaryTerm,
    )
    from app.persistence.models.tenant_site import TenantSite
    from app.services.business_dictionary import mappings
    from app.services.business_dictionary import metrics as dictionary
    from app.services.business_dictionary.mappings import MappingDraft
    from app.services.business_dictionary.metrics import MetricDraft
    from app.services.business_dictionary.seed import SEED

    async def wipe():
        async with async_session() as db:
            await db.execute(delete(DictionaryMapping).where(DictionaryMapping.customer_code == CC))
            await db.execute(delete(DictionarySource).where(DictionarySource.source_key == "atrisk_422"))
            keys = [ON_TIME, WENT]
            await db.execute(delete(DictionaryTerm).where(DictionaryTerm.metric_key.in_(keys)))
            await db.execute(delete(DictionaryMetric).where(DictionaryMetric.metric_key.in_(keys)))
            await db.execute(delete(DictionaryRoleGrant).where(DictionaryRoleGrant.principal == OWNER))
            await db.execute(delete(TenantSite).where(TenantSite.customer_code == CC))
            await db.commit()

    await wipe()
    await _sites("BRI")
    await dictionary.grant_publisher(OWNER, scope="*", granted_by="server operator", now=NOW)
    await mappings.add_source("atrisk_422", kind="builder",
                              adapter="report_builder:delivery_performance",
                              description="at-risk board deliveries", by=OWNER, now=NOW)
    # test-only keys and words, so a definition an owner published locally is never touched
    for draft in SEED:
        if draft.key not in ("deliveries_on_time", "deliveries_went"):
            continue
        draft = MetricDraft(**{**draft.__dict__, "key": f"{draft.key}_t422",
                               "name": f"{draft.name} 422",
                               "aliases": tuple(f"{a} 422" for a in draft.aliases)})
        number = await dictionary.create_draft(draft, by=OWNER, now=NOW)
        await dictionary.approve(draft.key, number, by=OWNER, now=NOW)
        await dictionary.publish(draft.key, number, by=OWNER, now=NOW)
        version = await mappings.create_draft(MappingDraft(
            metric_key=draft.key, source_key="atrisk_422", customer_code=CC, precedence=1),
            by=OWNER, now=NOW)
        await mappings.approve(CC, draft.key, "atrisk_422", version, by=OWNER, now=NOW)
        await mappings.publish(CC, draft.key, "atrisk_422", version, by=OWNER, now=NOW)
    yield
    await wipe()


async def test_the_metrics_tool_serves_on_time_and_went_from_the_delivery_builder(published):
    import json

    from app.services.analytics_agent import metric_tools
    from app.services.scoped_data import DataScope

    brighton = DataScope(CC, site_ids=("BRI",), selected_site="BRI")
    window = {"start": str(DAY), "end": str(DAY)}
    on_time = json.loads(await metric_tools.run_metric_tool(
        brighton, {"metric": ON_TIME, **window}))
    went = json.loads(await metric_tools.run_metric_tool(
        brighton, {"metric": WENT, **window}))
    assert on_time["value"] == pytest.approx(0.5) and went["value"] == pytest.approx(0.75)
    assert on_time["evidence"]["unknown"] == 1 and on_time["evidence"]["judged"] == 4
    assert on_time["provenance"]["adapter"] == "report_builder:delivery_performance"


async def test_r1_route_evidence_keeps_counts_and_places_never_the_other_figure(week):
    async with async_session() as db:
        report = await dp.read_in(db, CC, start=DAY, end=DAY)
    routes = report.to_record()["routes"]
    assert all("went_rate" not in r and "on_time_rate" not in r for r in routes)
    # Brighton's routes and London's route stay apart, each with its own warehouse
    assert {(r["warehouse"], r["route"]) for r in routes} == {("BRI", "BRI01"), ("BRI", "BRI04"),
                                                              ("LON", "LON02")}


def test_r1_an_answer_names_the_unknown_deliveries_beside_the_figure():
    import json

    from app.agent.runtime.governed import _result

    result = {"value": None, "metric": {"name": "Deliveries on time", "unit": "share of deliveries",
                                        "version": 1},
              "window": {"from": "2026-12-21", "to": "2026-12-21"}, "site": "BRI",
              "source": {"key": "atrisk", "mapping_version": 1}, "evidence": {"unknown": 3}}
    served, line = _result({"result": json.dumps(result)})
    assert served and "no figure: 3 unknown, none judged" in line
    result["value"] = 0.5
    assert "50%, 3 unknown left out" in _result({"result": json.dumps(result)})[1]


async def test_r1_two_delivery_figures_from_different_moments_are_not_stated():
    from app.agent.workflows.weekly_review import workers
    from app.agent.workflows.weekly_review.contracts import Week

    def figure(metric, fine):
        return {"value": 0.5, "definition": {"key": metric, "version": 1},
                "metric": {"key": metric, "name": metric, "version": 1, "unit": "share"},
                "site": "BRI", "window": {"from": "2026-12-21", "to": "2026-12-27",
                                                "timezone": "Europe/London"},
                "provenance": {"source": "s", "mapping_version": 1},
                "evidence": {"fine": fine, "held": 0, "missed": 1, "unknown": 0}}

    class Reader:
        async def read(self, week, metric):
            return figure(metric, 9 if metric == "deliveries_on_time" else 10)

    week = Week(customer_code=CC, site="BRI", start="2026-12-21", end="2026-12-27",
                stock_metrics=())
    section = await workers.deliveries_section(week, Reader())
    assert section.status == "failed" and "different moments" in section.reason


# ---- review 2 of chunk 422 ----

async def test_r2_a_site_reads_its_own_warehouses_not_its_id(week):
    # the site "NORTH" stands for warehouse LON: its id is not a warehouse code
    from sqlalchemy import delete

    from app.persistence.models.tenant_site import TenantSite, TenantSitePlace

    await _sites("NORTH")
    async with async_session() as db:
        db.add(TenantSitePlace(customer_code=CC, site_id="NORTH", company=None, warehouse="LON"))
        await db.commit()
    try:
        async with async_session() as db:
            report = await dp.read_in(db, CC, start=DAY, end=DAY, site_id="NORTH")
        assert (report.fine, report.held, report.missed) == (1, 0, 0)
    finally:
        async with async_session() as db:
            await db.execute(delete(TenantSite).where(TenantSite.customer_code == CC))
            await db.commit()


def _figure(metric, fine, *, site="BRI"):
    return {"value": 0.5, "definition": {"key": metric, "version": 1},
            "metric": {"key": metric, "name": metric, "version": 1, "unit": "share"},
            "site": site, "window": {"from": "2026-12-21", "to": "2026-12-27",
                                     "timezone": "Europe/London"},
            "source": {"key": "s", "mapping_version": 1},
            "provenance": {"source": "s", "mapping_version": 1},
            "evidence": {"fine": fine, "held": 0, "missed": 1, "unknown": 0}}


def test_r2_ask_refuses_two_delivery_figures_read_at_different_moments():
    import json

    from app.agent.runtime.governed import governed_answer

    def call(metric, fine, site="BRI"):
        return {"tool": "metrics", "result": json.dumps(_figure(metric, fine, site=site))}

    from app.agent.runtime import governed
    tool = governed.METRICS_TOOL
    calls = [dict(call("deliveries_on_time", 9), tool=tool),
             dict(call("deliveries_went", 10), tool=tool)]
    text, _ = governed_answer("", calls)
    assert "different moments" in text and "50%" not in text
    # the same counts, or another site, are shown
    calls = [dict(call("deliveries_on_time", 9), tool=tool),
             dict(call("deliveries_went", 9), tool=tool),
             dict(call("deliveries_went", 10, site="LON"), tool=tool)]
    text, _ = governed_answer("", calls)
    assert "different moments" not in text and text.count("50%") == 3


async def test_r2_a_retry_compares_the_new_read_with_the_kept_figure():
    from app.agent.orchestration.orchestrator import RetryWithProgress
    from app.agent.workflows.weekly_review import workers
    from app.agent.workflows.weekly_review.contracts import Week

    week = Week(customer_code=CC, site="BRI", start="2026-12-21", end="2026-12-27")

    class First:
        async def read(self, read_week, metric):
            if metric == "deliveries_went":
                return {"unsupported": "source_unavailable", "detail": "timed_out: slow"}
            return _figure(metric, 9)

    with pytest.raises(RetryWithProgress) as retry:
        await workers.deliveries_section(week, First(), is_last_attempt=False)
    progress = workers.StockProgress.from_record(retry.value.progress)
    assert progress.counts == {"deliveries_on_time": (9, 0, 1, 0)}

    class Second:
        async def read(self, read_week, metric):
            return _figure(metric, 10)   # a delivery closed between the attempts

    section = await workers.deliveries_section(week, Second(), progress=progress)
    assert section.status == "failed" and "different moments" in section.reason


async def test_r3_an_unknown_site_or_an_unchosen_company_reads_nothing(week):
    from unittest.mock import patch

    from app.services.report_builders.snapshot import site_places
    from app.services.scoped_data import places

    async with async_session() as db:
        assert await site_places(db, CC, "BRX") == ()          # not a site of the tenant
        assert await site_places(db, CC, "BRI") == ((None, "BRI"),)

        async def two_companies(_db, _cc):
            return ["701", "702"], ["701", "702"]

        with patch.object(places.access, "company_census", two_companies):
            assert await site_places(db, CC, "BRI") == ()

        async def all_disabled(_db, _cc):
            return [], ["701"]

        from app.services.report_builders import snapshot
        with patch.object(places.access, "company_census", all_disabled), \
                patch.object(snapshot.access, "company_census", all_disabled):
            assert await site_places(db, CC, "BRI") == ()
