"""Chunk 415 (Gate 2 step J, part 1): every governed tool declares the definition it uses.

The owner's rule (22 Dec 2026, plan step J): a tool that produces a governed business answer - a
KPI, a count, a list or a status - declares the dictionary definition it uses. The classifier
proposes what the person wants; the tool resolves and enforces the published definition, and
refuses when it cannot serve it, with no substitute of its own; the executor checks the tenant,
company and site before any source read. Acceptance tests 35, 36 and 38 are here; 37 (a raw
lookup by id needs no definition) is in `test_governed_raw_lookup_chunk415.py`.
"""

import dataclasses
import json

import pytest
from sqlalchemy import delete

from app.agent.capabilities.governed import checked_governed_result
from app.agent.capabilities.spec import ToolSpec
from app.config.database import async_session
from app.persistence.models.business_dictionary import (
    DictionaryMapping,
    DictionaryMetric,
    DictionaryTerm,
)
from app.services import source_adapters
from app.services.analytics_agent import metric_tools
from app.services.business_dictionary import mappings
from app.services.business_dictionary import metrics as dictionary
from app.services.business_dictionary.mappings import MappingDraft
from app.services.business_dictionary.metrics import MetricDraft
from app.services.scoped_data import DataScope
from app.services.scoped_data.scope import Place
from tests import test_metric_tool_chunk413 as chunk413
from tests.test_metric_tool_chunk413 import BRIGHTON, CC, DAY, KEY, NOW, OWNER

SHORT = "short_lines_415"
served = chunk413.served  # fill rate published and mapped to the WMS builder for CC


async def _call(tool: str, scope: DataScope, **args) -> dict:
    return json.loads(await metric_tools.run(tool, scope, args))


@pytest.fixture
async def short_published(served):
    """Short pick lines published on the same WMS builder; Brighton's bread was short (8 of 10),
    its milk was not (12 of 10)."""
    await dictionary.create_draft(MetricDraft(
        key=SHORT, name="Short pick lines 415", counts="pick lines picked under their order",
        grain="pick line", window="event time", missing_data="left out", unit="lines",
        builder="fill_rate", output="short_lines", aliases=("short pick lines 415",)),
        by=OWNER, now=NOW)
    await dictionary.approve(SHORT, 1, by=OWNER, now=NOW)
    await dictionary.publish(SHORT, 1, by=OWNER, now=NOW)
    version = await mappings.create_draft(MappingDraft(metric_key=SHORT, source_key="wms_413",
                                                       customer_code=CC, precedence=1),
                                          by=OWNER, now=NOW)
    await mappings.approve(CC, SHORT, "wms_413", version, by=OWNER, now=NOW)
    await mappings.publish(CC, SHORT, "wms_413", version, by=OWNER, now=NOW)
    yield
    async with async_session() as db:
        await db.execute(delete(DictionaryMapping).where(DictionaryMapping.metric_key == SHORT))
        await db.execute(delete(DictionaryTerm).where(DictionaryTerm.metric_key == SHORT))
        await db.execute(delete(DictionaryMetric).where(DictionaryMetric.metric_key == SHORT))
        await db.commit()


# ---- the declaration and its check in the executor ----

def test_the_governed_tools_declare_how_they_choose_their_definition():
    specs = {spec["name"]: ToolSpec.from_dict("analytics", spec) for spec in metric_tools.METRIC_TOOLS}
    assert specs[metric_tools.GET_METRIC].governed_definition == "resolved"
    assert specs[metric_tools.LIST_METRIC_ROWS].governed_definition == "resolved"


def test_a_governed_success_without_its_definition_is_refused_by_the_executor():
    bare = json.dumps({"value": 0.9})
    out = json.loads(checked_governed_result("resolved", "get_metric", bare))
    assert out["error"].startswith("get_metric gave no published definition")
    declared = json.dumps({"value": 0.9, "definition": {"key": "fill_rate", "version": 1},
                           "provenance": {"source": "wms", "mapping_version": 1}})
    assert checked_governed_result("resolved", "get_metric", declared) == declared
    # a tool with a fixed definition must give that one, never another
    out = json.loads(checked_governed_result("units_short", "stock_section", declared))
    assert "fill_rate" in out["error"] and "units_short" in out["error"]
    # a refusal passes as it is: it supplies no figure
    refusal = json.dumps({"error": "metric not available: no_coverage"})
    assert checked_governed_result("resolved", "get_metric", refusal) == refusal
    # an ungoverned tool is not checked
    assert checked_governed_result(None, "get_transaction", bare) == bare


# ---- acceptance test 35: a count and its supporting list agree ----

async def test_35_the_count_and_its_list_agree_and_name_the_same_definition(short_published):
    window = {"start": str(DAY), "end": str(DAY)}
    count = await _call(metric_tools.GET_METRIC, BRIGHTON, metric=SHORT, **window)
    listed = await _call(metric_tools.LIST_METRIC_ROWS, BRIGHTON, metric=SHORT, **window)
    assert count["value"] == 1
    assert listed["total"] == count["value"] == len(listed["rows"]) and listed["is_complete"]
    assert listed["rows"][0]["expected"] == "10" and listed["rows"][0]["picked"] == "8"
    # the same definition, version, grain, window, scope and provenance
    assert count["definition"] == listed["definition"] == {"key": SHORT, "version": 1}
    assert listed["grain"] == "pick line" and listed["window"] == count["window"]
    assert listed["site"] == count["site"] == "BRI"
    for field in ("source", "mapping_version", "adapter", "adapter_version"):
        assert listed["provenance"][field] == count["provenance"][field], field


async def test_35_a_list_names_its_total_from_the_same_snapshot_when_cut(short_published):
    listed = await _call(metric_tools.LIST_METRIC_ROWS, BRIGHTON, metric=KEY, start=str(DAY),
                         end=str(DAY), limit=1)
    # fill rate's supporting rows are every judged line: two, one shown
    assert listed["total"] == 2 and len(listed["rows"]) == 1 and not listed["is_complete"]


# ---- acceptance test 36: unavailable, never a substitute ----

async def test_36_an_unpublished_definition_gives_no_count_and_no_list(served):
    for tool in (metric_tools.GET_METRIC, metric_tools.LIST_METRIC_ROWS):
        out = await _call(tool, BRIGHTON, metric="short pick lines 415", start=str(DAY),
                          end=str(DAY))
        assert out["unsupported"] == "no_published_metric", tool
        assert not {"value", "rows", "total"} & set(out), tool


async def test_36_a_source_that_cannot_list_is_unavailable_not_replaced(short_published,
                                                                        monkeypatch):
    # the source serves the count but has no supporting list: the list is refused, and no
    # other source or tool is asked in its place
    spec = source_adapters.ADAPTERS["report_builder:fill_rate"]
    monkeypatch.setitem(source_adapters.ADAPTERS, "report_builder:fill_rate",
                        dataclasses.replace(spec, rows=None))
    out = await _call(metric_tools.LIST_METRIC_ROWS, BRIGHTON, metric=SHORT, start=str(DAY),
                      end=str(DAY))
    assert out["unsupported"] == "source_unavailable" and "rows_not_supported" in out["detail"]
    assert "rows" not in out


# ---- acceptance test 38: a published definition grants no access ----

@pytest.fixture
def no_source_read(monkeypatch):
    """Fails the test if any source is read."""
    async def must_not_read(*_args, **_kwargs):
        raise AssertionError("a source was read")

    monkeypatch.setattr(source_adapters, "run", must_not_read)
    monkeypatch.setattr(source_adapters, "run_rows", must_not_read)


@pytest.mark.parametrize("scope, reason", [
    (DataScope(CC, site_ids=("BRI",), selected_site="LON"), "not_in_scope"),       # a site
    # another tenant: the definition is published, but no mapping covers that tenant
    (DataScope("other-tenant-415", site_ids=("BRI",), selected_site="BRI"), "no_coverage"),
    # the person's company holds no place at the selected site
    (DataScope(CC, site_ids=("BRI",), selected_site="BRI", company="999",
               places=(Place("701", "BRI"),)), "no_site"),
])
async def test_38_a_published_definition_grants_no_access(short_published, no_source_read,
                                                          scope, reason):
    for tool in (metric_tools.GET_METRIC, metric_tools.LIST_METRIC_ROWS):
        out = await _call(tool, scope, metric=SHORT, start=str(DAY), end=str(DAY))
        assert out["unsupported"] == reason and not {"value", "rows"} & set(out), (tool, out)
