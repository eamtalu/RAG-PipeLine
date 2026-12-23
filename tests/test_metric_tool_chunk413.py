"""Chunk 413 (Gate 2 chunk M, third part): one reusable metrics tool, and the classifier's glossary.

The model asks for a metric by its published id or one of its words, for a site and window; it
never writes a formula or chooses a source. Code resolves the published definition and the source
(chunk 412), runs the source's adapter, and returns the figure with its source, the mapping and
metric versions, the window and the evidence (owner, 22 Dec 2026, Q1 a). The classifier is shown
the published metric words, so a newly published metric is known by name.
"""

import json
from datetime import date, datetime, timedelta, timezone

import pytest
from sqlalchemy import delete

from app.agent.contracts import AgentRequest, Principal
from app.api.v1 import analytics as api
from app.config.database import async_session
from app.persistence.models.business_dictionary import (
    DictionaryMapping,
    DictionaryMetric,
    DictionaryRoleGrant,
    DictionarySource,
    DictionaryTerm,
)
from app.persistence.models.tenant_site import TenantSite
from app.services.analytics_agent import metric_tools
from app.services.business_dictionary import mappings
from app.services.business_dictionary import metrics as dictionary
from app.services.business_dictionary.mappings import MappingDraft
from app.services.business_dictionary.metrics import MetricDraft
from app.services.scoped_data import DataScope
from tests.golden.plant import BODY, T0, fact, register_analytics_tenant, wipe_analytics

CC = "metric413"
KEY = "fill_rate_413"
OWNER = "owner-413"
NOW = datetime(2026, 12, 22, 17, 0, tzinfo=timezone.utc)
DAY = T0.date()  # the morning the planted picks happen on, 18 Sep 2026
SETTLEMENT = {**BODY, "carry": [*BODY["carry"], "warehouse"]}
BRIGHTON = DataScope(CC, site_ids=("BRI",), selected_site="BRI")


async def _wipe():
    async with async_session() as db:
        await db.execute(delete(DictionaryMapping).where(DictionaryMapping.customer_code == CC))
        await db.execute(delete(DictionarySource).where(DictionarySource.source_key == "wms_413"))
        await db.execute(delete(DictionaryTerm).where(DictionaryTerm.metric_key == KEY))
        await db.execute(delete(DictionaryMetric).where(DictionaryMetric.metric_key == KEY))
        await db.execute(delete(DictionaryRoleGrant).where(DictionaryRoleGrant.principal == OWNER))
        await db.execute(delete(TenantSite).where(TenantSite.customer_code == CC))
        await db.commit()
    await wipe_analytics(CC)


@pytest.fixture
async def served():
    """Brighton's bread (10 ordered, 8 picked) and milk (10 ordered, 12 picked) on 18 Sep, fill
    rate published and mapped to the WMS builder for every site of the customer."""
    await _wipe()
    await register_analytics_tenant(CC)
    async with async_session() as db:
        db.add(TenantSite(customer_code=CC, site_id="BRI", name="Brighton"))
        db.add(TenantSite(customer_code=CC, site_id="LON", name="London"))
        db.add(fact(CC, 0, 10, 8, rep="BREAD", item="item-b"))
        db.add(fact(CC, 1, 10, 12, rep="MILK", item="item-m"))
        await db.commit()
        await api.create_settlement(body=SETTLEMENT, backfill=True, customer=CC, db=db)
    await dictionary.grant_publisher(OWNER, scope="*", granted_by="server operator", now=NOW)
    await dictionary.create_draft(MetricDraft(
        key=KEY, name="Fill rate 413", counts="units picked of units expected", grain="pick line",
        window="event time", missing_data="left out", unit="share", builder="fill_rate.2",
        output="fill_rate", aliases=("fill rate 413",)), by=OWNER, now=NOW)
    await dictionary.approve(KEY, 1, by=OWNER, now=NOW)
    await dictionary.publish(KEY, 1, by=OWNER, now=NOW)
    await mappings.add_source("wms_413", kind="builder", adapter="report_builder:fill_rate",
                              description="WMS pick confirmations", by=OWNER, now=NOW)
    version = await mappings.create_draft(MappingDraft(metric_key=KEY, source_key="wms_413",
                                                       customer_code=CC, precedence=1),
                                          by=OWNER, now=NOW)
    await mappings.approve(CC, KEY, "wms_413", version, by=OWNER, now=NOW)
    await mappings.publish(CC, KEY, "wms_413", version, by=OWNER, now=NOW)
    yield
    await _wipe()


async def _ask(scope: DataScope, **args) -> dict:
    return json.loads(await metric_tools.run_metric_tool(scope, args))


async def test_the_tool_returns_the_figure_with_its_source_versions_window_and_evidence(served):
    out = await _ask(BRIGHTON, metric=KEY, start=str(DAY), end=str(DAY))
    assert out["metric"] == {"key": KEY, "name": "Fill rate 413", "version": 1, "unit": "share"}
    assert out["value"] == pytest.approx(0.9)
    assert out["site"] == "BRI"
    assert out["source"].items() >= {"key": "wms_413", "mapping_version": 1,
                                     "rule": "precedence 1 of 1 covering mappings",
                                     "adapter": "report_builder:fill_rate",
                                     "adapter_version": "fill_rate.2"}.items()
    # units ordered per unit kind; these items are not in the item list (chunk 419)
    assert out["evidence"]["units_expected"] == {"unknown": "20"}
    assert out["evidence"]["pick_lines"] == 2
    assert out["is_complete"] is True
    assert out["window"]["from"] == str(DAY) and out["window"]["to"] == str(DAY)


async def test_the_model_may_name_the_metric_by_one_of_its_words(served):
    out = await _ask(BRIGHTON, metric="Fill-Rate 413", start=str(DAY), end=str(DAY))
    assert out["metric"]["key"] == KEY and out["value"] == pytest.approx(0.9)


async def test_the_site_defaults_to_the_one_selected_and_another_site_is_refused(served):
    assert (await _ask(BRIGHTON, metric=KEY, start=str(DAY), end=str(DAY)))["site"] == "BRI"
    out = await _ask(BRIGHTON, metric=KEY, site="LON", start=str(DAY), end=str(DAY))
    # the site comes from the trusted context; a different one from the model is refused
    assert (out["unsupported"], out["detail"]) == ("site_mismatch", "the selected site is BRI")


async def test_an_unknown_or_unpublished_metric_gives_a_reason_never_a_number(served):
    out = await _ask(BRIGHTON, metric="weather", start=str(DAY), end=str(DAY))
    assert out["unsupported"] == "no_published_metric" and "value" not in out


async def test_a_window_must_be_dates_in_order_and_bounded(served):
    out = await _ask(BRIGHTON, metric=KEY, start=str(DAY), end=str(DAY - timedelta(days=1)))
    assert out["unsupported"] == "bad_window"
    out = await _ask(BRIGHTON, metric=KEY, start="2026-01-01", end="2026-12-31")
    assert out["unsupported"] == "bad_window"


async def test_the_tool_is_offered_to_the_analyst_in_the_analytics_namespace():
    from app.services.analytics_agent.namespaces import analytics_namespace

    names = {spec.name for spec in analytics_namespace().specs}
    assert metric_tools.GET_METRIC in names
    spec = next(s for s in analytics_namespace().specs if s.name == metric_tools.GET_METRIC)
    assert spec.cost_class == "read" and not spec.side_effects


# ---- the glossary ----

async def test_the_glossary_holds_the_published_metrics_words(served):
    words = (await dictionary.glossary(customer_code=CC, sites=("BRI",)))["metrics"]
    assert "Fill rate 413" in words and "fill rate 413" in words


def test_a_request_carries_a_glossary_and_it_is_empty_unless_the_channel_fills_it():
    request = AgentRequest("r1", CC, Principal(CC, "u1"), "analytics", "fill rate?", None)
    assert request.glossary == {}
    filled = AgentRequest("r1", CC, Principal(CC, "u1"), "analytics", "fill rate?", None,
                          glossary={"metrics": ("Fill rate",)})
    assert filled.glossary["metrics"] == ("Fill rate",)


def test_the_classifier_is_shown_the_requests_glossary_not_an_empty_one():
    from app.agent.gateway import shadow

    text = open(shadow.__file__).read()
    assert "glossary=request.glossary" in text and "glossary={}" not in text


# ---- Codex review of step M, 22 Dec 2026 ----

async def test_review_the_read_keeps_the_scopes_company_not_just_the_warehouse(served):
    """Company 702's history shares Brighton's warehouse code; a 701 person must not count it."""
    from sqlalchemy import update

    from app.persistence.models.analytics_fact import AnalyticsFact
    from app.persistence.models.analytics_settlement import AnalyticsSettledRow, AnalyticsSettlement

    async with async_session() as db:
        await db.execute(update(AnalyticsFact).where(AnalyticsFact.customer_code == CC)
                         .values(company="701"))
        other = fact(CC, 5, 10, 0, rep="OTHER", item="item-o")  # 702's line: nothing picked
        other.company = "702"
        db.add(other)
        # settle again over the changed facts
        await db.execute(delete(AnalyticsSettledRow).where(AnalyticsSettledRow.customer_code == CC))
        await db.execute(delete(AnalyticsSettlement).where(AnalyticsSettlement.customer_code == CC))
        await db.commit()
        await api.create_settlement(body=SETTLEMENT, backfill=True, customer=CC, db=db)
    scope_701 = DataScope(CC, site_ids=("BRI",), selected_site="BRI", company="701")
    out = await _ask(scope_701, metric=KEY, start=str(DAY), end=str(DAY))
    assert out["value"] == pytest.approx(0.9) and out["evidence"]["pick_lines"] == 2


async def test_review_a_closed_scope_reads_nothing():
    closed = DataScope(CC, site_ids=("BRI",), selected_site="BRI", closed_reason="no company")
    out = await _ask(closed, metric=KEY, start=str(DAY), end=str(DAY))
    assert out["unsupported"] == "closed_scope"


async def test_review_a_refusal_is_an_error_result_never_evidence(served):
    from app.agent.runtime.grounded import has_own_data

    raw = await metric_tools.run_metric_tool(BRIGHTON, {"metric": "weather", "start": "2026-12-21",
                                                         "end": "2026-12-21"})
    assert raw.lstrip().startswith('{"error"')
    assert not has_own_data([{"tool": metric_tools.GET_METRIC, "result": raw}], frozenset())


async def test_review_the_model_cannot_narrow_all_sites_to_one_site(served):
    all_sites = DataScope(CC, all_sites=True)
    out = await _ask(all_sites, metric=KEY, start=str(DAY), end=str(DAY))
    assert out["unsupported"] == "all_sites_not_supported"
    out = await _ask(all_sites, metric=KEY, site="BRI", start=str(DAY), end=str(DAY))
    assert out["unsupported"] == "all_sites_not_supported"
    out = await _ask(BRIGHTON, metric=KEY, site="LON", start=str(DAY), end=str(DAY))
    assert out["unsupported"] == "site_mismatch"
    schema = metric_tools.METRIC_TOOLS[0]["input_schema"]["properties"]
    assert "site" not in schema


# ---- Codex's second review of step M, 22 Dec 2026 ----

async def test_review2_a_scope_without_operations_reads_no_pick_rows(served):
    """The metric runs through the scoped reader: a scope whose categories exclude operations
    gets no operational row, so no figure."""
    no_operations = DataScope(CC, site_ids=("BRI",), selected_site="BRI", categories=())
    raw = await metric_tools.run_metric_tool(no_operations, {"metric": KEY, "start": str(DAY),
                                                             "end": str(DAY)})
    # a denied category is refused before any read, as an error: never a grounded zero
    assert raw.lstrip().startswith('{"error"')
    assert json.loads(raw)["unsupported"] == "category_closed"


async def test_review2_all_sites_is_refused_even_when_one_site_is_active(served):
    async with async_session() as db:
        await db.execute(delete(TenantSite).where(TenantSite.customer_code == CC,
                                                  TenantSite.site_id == "LON"))
        await db.commit()
    out = await _ask(DataScope(CC, all_sites=True), metric=KEY, start=str(DAY), end=str(DAY))
    assert out["unsupported"] == "all_sites_not_supported"


async def test_review2_the_glossary_holds_only_metrics_mapped_for_the_persons_site(served):
    covered = await dictionary.glossary(customer_code=CC, sites=("BRI",))
    assert "Fill rate 413" in covered["metrics"]
    assert await dictionary.glossary(customer_code="nobody-413", sites=("BRI",)) == {}
    assert await dictionary.glossary(customer_code=CC, sites=()) == {}  # All sites: none



# ---- Codex's third review of step M, 22 Dec 2026 ----

async def test_review3_two_entries_for_one_warehouse_count_its_lines_once(served):
    from app.persistence.models.analytics_fact import AnalyticsFact
    from app.services.scoped_data.scope import Place
    from sqlalchemy import update

    from app.persistence.models.analytics_settlement import AnalyticsSettledRow, AnalyticsSettlement

    async with async_session() as db:
        await db.execute(update(AnalyticsFact).where(AnalyticsFact.customer_code == CC)
                         .values(company="701"))
        await db.execute(delete(AnalyticsSettledRow).where(AnalyticsSettledRow.customer_code == CC))
        await db.execute(delete(AnalyticsSettlement).where(AnalyticsSettlement.customer_code == CC))
        await db.commit()
        await api.create_settlement(body=SETTLEMENT, backfill=True, customer=CC, db=db)
    # "any company / BRI" and "701 / BRI" both resolve to 701 / BRI for a 701 person
    doubled = DataScope(CC, site_ids=("BRI",), selected_site="BRI", company="701",
                        places=(Place(None, "BRI"), Place("701", "BRI")))
    out = await _ask(doubled, metric=KEY, start=str(DAY), end=str(DAY))
    assert out["evidence"]["pick_lines"] == 2 and out["evidence"]["lines_in_full"] == 1


async def test_review3_the_glossary_holds_the_metric_ids_the_resolver_accepts(served):
    assert KEY in (await dictionary.glossary(customer_code=CC, sites=("BRI",)))["metrics"]


# ---- Codex's fifth review of step M, 22 Dec 2026 ----

async def test_review5_the_evidence_holds_no_other_metrics_figure(served):
    out = await _ask(BRIGHTON, metric=KEY, start=str(DAY), end=str(DAY))
    assert not {"units_short", "short_lines", "lines_in_full_rate"} & set(out["evidence"])
    assert out["evidence"]["pick_lines"] == 2


async def test_review5_an_unaccented_spelling_finds_the_accented_alias(served):
    from app.services.business_dictionary.metrics import MetricDraft as Draft

    await dictionary.create_draft(Draft(
        key=KEY, name="Fill rate 413", counts="units picked of units expected", grain="pick line",
        window="event time", missing_data="left out", unit="share", builder="fill_rate.2",
        output="fill_rate", aliases=("fill rate 413", "taux de conformité 413")),
        by=OWNER, now=NOW)
    await dictionary.approve(KEY, 2, by=OWNER, now=NOW)
    await dictionary.publish(KEY, 2, by=OWNER, now=NOW)
    version = await mappings.create_draft(MappingDraft(metric_key=KEY, source_key="wms_413",
                                                       customer_code=CC, precedence=1),
                                          by=OWNER, now=NOW)
    await mappings.approve(CC, KEY, "wms_413", version, by=OWNER, now=NOW)
    await mappings.publish(CC, KEY, "wms_413", version, by=OWNER, now=NOW)
    out = await _ask(BRIGHTON, metric="taux de conformite 413", start=str(DAY), end=str(DAY))
    assert out["metric"]["key"] == KEY and out["value"] == pytest.approx(0.9)
