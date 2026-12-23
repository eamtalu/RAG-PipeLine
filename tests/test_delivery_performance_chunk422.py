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


@pytest.fixture
async def week():
    await fx.wipe(CC)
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
    from app.services.business_dictionary.seed import SEED

    async def wipe():
        async with async_session() as db:
            await db.execute(delete(DictionaryMapping).where(DictionaryMapping.customer_code == CC))
            await db.execute(delete(DictionarySource).where(DictionarySource.source_key == "atrisk_422"))
            keys = ["deliveries_on_time", "deliveries_went"]
            await db.execute(delete(DictionaryTerm).where(DictionaryTerm.metric_key.in_(keys)))
            await db.execute(delete(DictionaryMetric).where(DictionaryMetric.metric_key.in_(keys)))
            await db.execute(delete(DictionaryRoleGrant).where(DictionaryRoleGrant.principal == OWNER))
            await db.execute(delete(TenantSite).where(TenantSite.customer_code == CC))
            await db.commit()

    from tests.golden.plant import register_analytics_tenant

    await wipe()
    await register_analytics_tenant(CC)
    async with async_session() as db:
        db.add(TenantSite(customer_code=CC, site_id="BRI", name="Brighton"))
        await db.commit()
    await dictionary.grant_publisher(OWNER, scope="*", granted_by="server operator", now=NOW)
    await mappings.add_source("atrisk_422", kind="builder",
                              adapter="report_builder:delivery_performance",
                              description="at-risk board deliveries", by=OWNER, now=NOW)
    for draft in SEED:
        if draft.key not in ("deliveries_on_time", "deliveries_went"):
            continue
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
        brighton, {"metric": "deliveries_on_time", **window}))
    went = json.loads(await metric_tools.run_metric_tool(
        brighton, {"metric": "deliveries_went", **window}))
    assert on_time["value"] == pytest.approx(0.5) and went["value"] == pytest.approx(0.75)
    assert on_time["evidence"]["unknown"] == 1 and on_time["evidence"]["judged"] == 4
    assert on_time["provenance"]["adapter"] == "report_builder:delivery_performance"
