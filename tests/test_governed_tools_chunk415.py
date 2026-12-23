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
        builder="fill_rate.2", output="short_lines", aliases=("short pick lines 415",)),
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
    specs = {spec["name"]: ToolSpec.from_dict("analytics", spec)
             for spec in metric_tools.METRIC_TOOLS}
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
    assert listed["total"] == count["value"] == len(listed["rows"])
    assert listed["is_list_complete"] and listed["is_complete"]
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
    assert listed["total"] == 2 and len(listed["rows"]) == 1
    assert listed["is_list_complete"] is False and listed["is_complete"] is True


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


# ---- Codex's review of step J part 1, 22 Dec 2026 ----

async def test_j1_the_executor_refuses_a_governed_call_its_namespace_does_not_authorize():
    from app.agent.capabilities.registry import ToolRegistry
    from app.agent.capabilities.spec import Namespace
    from tests.agent_helpers import context_for, request_for

    reached = []

    async def runner(_context, _request, _name, _args):
        reached.append(_name)
        return json.dumps({"value": 1, "definition": {"key": "k", "version": 1},
                           "provenance": {"source": "s", "mapping_version": 1}})

    governed = ToolSpec(namespace="t415", name="governed_read", description="d",
                        input_schema={"type": "object", "properties": {}},
                        governed_definition="resolved")

    async def deny(_context, _request, _name, _args):
        return {"error": "that site is not one of yours", "unsupported": "not_in_scope"}

    for authorize, refusal in ((deny, "not one of yours"), (None, "no scope check")):
        registry = ToolRegistry([Namespace(name="t415", specs=(governed,), runner=runner,
                                           authorize=authorize)])
        tools = registry.bind(context_for("c415"), request_for("c415", "q"), ("t415",))
        out = json.loads(await tools.tools[0].ainvoke({}))
        assert refusal in out["error"] and reached == []


def test_j1_the_result_check_demands_real_versions_and_empty_refusals():
    malformed = json.dumps({"value": 1, "definition": {"key": "k", "version": True},
                            "provenance": {"source": "s", "mapping_version": "draft"}})
    assert "error" in json.loads(checked_governed_result("resolved", "t", malformed))
    leaky = json.dumps({"error": "metric not available: x", "unsupported": "x",
                        "detail": "d", "value": 0.9, "rows": [1]})
    assert json.loads(checked_governed_result("resolved", "t", leaky)) == {
        "error": "metric not available: x", "unsupported": "x", "detail": "d"}


async def test_j1_a_list_keeps_the_sources_completeness_apart_from_its_cut(short_published,
                                                                          monkeypatch):
    from app.services.source_adapters.contract import AdapterResult

    async def incomplete(*_args, **_kwargs):
        return AdapterResult(record={"short_lines": 1}, is_complete=False,
                             adapter="report_builder:fill_rate", adapter_version="fill_rate.1",
                             rows=({"key": "BREAD"},), total=1)

    monkeypatch.setattr(source_adapters, "run_rows", incomplete)
    listed = await _call(metric_tools.LIST_METRIC_ROWS, BRIGHTON, metric=SHORT,
                         start=str(DAY), end=str(DAY))
    assert listed["is_complete"] is False and listed["is_list_complete"] is True


async def test_j1_rows_that_do_not_reconcile_with_the_figure_are_refused():
    from datetime import datetime, timedelta, timezone

    from app.services.source_adapters.canonical import FILL_RATE_CONTRACT
    from app.services.source_adapters.contract import (
        AdapterSpec, AdapterUnavailable, SourceFacts, SourceLimits, SourceRequest, SourceRows)
    from tests.test_source_connectors_chunk414 import GOOD

    start = datetime(2026, 12, 21, tzinfo=timezone.utc)
    request = SourceRequest(customer_code=CC, site="BRI", places=(("701", "BRI"),), start=start,
                            end=start + timedelta(days=1), now=start + timedelta(days=2),
                            session_factory=async_session)

    def spec_with(rows, total):
        async def read(_request, _which, _limit):
            return SourceRows(facts=SourceFacts(record=GOOD, is_complete=True), rows=rows,
                              total=total)

        async def fetch(_request):
            raise AssertionError("not used")

        return AdapterSpec(name="test:rows", version="r1", kinds=("database",),
                           outputs=("short_lines",), contract=FILL_RATE_CONTRACT,
                           limits=SourceLimits(timeout_seconds=1), fetch=fetch, rows=read)

    # GOOD has one short line: no rows and a total of 0, more rows than the limit, or more
    # rows than the total are all refused
    short = _row("BREAD", "10", "8")
    for rows, total, limit in (((), 0, 5), ((short, short), 1, 5), ((short,), 1, 0)):
        with pytest.raises(AdapterUnavailable) as down:
            await source_adapters.run_rows_spec(spec_with(rows, total), request, "short_lines",
                                                max(limit, 1) if limit else 0)
        assert down.value.reason == "contract_broken", (rows, total, limit)
    ok = await source_adapters.run_rows_spec(spec_with((short,), 1), request, "short_lines", 5)
    assert ok.total == 1


# ---- Codex's second review of step J part 1, 22 Dec 2026 ----

@pytest.mark.parametrize("scope, reason", [
    (DataScope(CC, site_ids=("BRI",), selected_site="LON"), "not_in_scope"),
    (DataScope(CC, site_ids=("BRI", "LON"), selected_site="BRI"), "scope_not_narrowed"),
])
async def test_j2_the_real_analytics_executor_refuses_an_unnarrowed_scope(monkeypatch, scope,
                                                                         reason):
    from tests.agent_helpers import context_for, request_for, tool_registry

    async def must_not_run(*_args, **_kwargs):
        raise AssertionError("the governed tool ran")

    monkeypatch.setattr(metric_tools, "run", must_not_run)
    tools = tool_registry().bind(context_for(CC), request_for(CC, "q", data_scope=scope),
                                 ("analytics",))
    get_metric = next(t for t in tools.tools if t.name == metric_tools.GET_METRIC)
    out = json.loads(await get_metric.ainvoke({"metric": KEY, "start": str(DAY),
                                               "end": str(DAY)}))
    assert out["unsupported"] == reason and set(out) <= {"error", "unsupported", "detail"}


def test_j2_a_refusal_is_known_by_its_error_key_wherever_it_stands():
    first = json.dumps({"definition": {"key": "k", "version": 1}, "value": 0.9,
                        "error": "not available"})
    assert json.loads(checked_governed_result("resolved", "t", first)) == {
        "error": "not available"}
    empty = json.dumps({"error": None, "value": 0.9})
    assert json.loads(checked_governed_result("resolved", "t", empty)) == {
        "error": "the governed tool refused"}


async def test_j2_every_listed_row_must_fit_the_figure():
    from datetime import datetime, timedelta, timezone

    from app.services.source_adapters.canonical import FILL_RATE_CONTRACT
    from app.services.source_adapters.contract import (
        AdapterSpec, AdapterUnavailable, SourceFacts, SourceLimits, SourceRequest, SourceRows)
    from tests.test_source_connectors_chunk414 import GOOD

    start = datetime(2026, 12, 21, tzinfo=timezone.utc)
    request = SourceRequest(customer_code=CC, site="BRI", places=(("701", "BRI"),), start=start,
                            end=start + timedelta(days=1), now=start + timedelta(days=2),
                            session_factory=async_session)

    def spec_with(row):
        async def read(_request, _which, _limit):
            return SourceRows(facts=SourceFacts(record=GOOD, is_complete=True), rows=(row,),
                              total=1)

        async def fetch(_request):
            raise AssertionError("not used")

        return AdapterSpec(name="test:rows", version="r1", kinds=("database",),
                           outputs=("short_lines",), contract=FILL_RATE_CONTRACT,
                           limits=SourceLimits(timeout_seconds=1), fetch=fetch, rows=read)

    for row in (_row("MILK", "10", "10"),                              # picked in full
                _row("X", "ten", "8"),                                 # not a quantity
                {**_row("Y", None, "8")}):                             # no expected
        with pytest.raises(AdapterUnavailable) as down:
            await source_adapters.run_rows_spec(spec_with(row), request, "short_lines", 5)
        assert down.value.reason == "contract_broken", row
    ok = await source_adapters.run_rows_spec(
        spec_with(_row("BREAD", "10", "8")), request, "short_lines", 5)
    assert ok.total == 1


async def test_j2_the_answer_explains_an_executor_refusal_by_its_reason(monkeypatch):
    from app.agent.runtime.governed import governed_answer
    from tests.agent_helpers import context_for, request_for, tool_registry

    scope = DataScope(CC, site_ids=("BRI",), selected_site="BRI")
    tools = tool_registry().bind(context_for(CC), request_for(CC, "q", data_scope=scope),
                                 ("analytics",))
    get_metric = next(t for t in tools.tools if t.name == metric_tools.GET_METRIC)
    result = await get_metric.ainvoke({"metric": KEY, "site": "LON", "start": str(DAY),
                                       "end": str(DAY)})
    answer, _ = governed_answer("", [{"tool": "get_metric", "args": {}, "result": result}])
    assert "another site than the one selected" in answer


# ---- Codex's third review of step J part 1, 22 Dec 2026 ----

def _rows_gate(rows, total, record=None):
    """The rows gate over a stub source: the request is 21 Dec, place (701, BRI)."""
    from datetime import datetime, timedelta, timezone

    from app.services.source_adapters.canonical import FILL_RATE_CONTRACT
    from app.services.source_adapters.contract import (
        AdapterSpec, SourceFacts, SourceLimits, SourceRequest, SourceRows)
    from tests.test_source_connectors_chunk414 import GOOD

    start = datetime(2026, 12, 21, tzinfo=timezone.utc)
    request = SourceRequest(customer_code=CC, site="BRI", places=(("701", "BRI"),), start=start,
                            end=start + timedelta(days=1), now=start + timedelta(days=2),
                            session_factory=async_session)

    async def read(_request, _which, _limit):
        return SourceRows(facts=SourceFacts(record=record or GOOD, is_complete=True),
                          rows=rows, total=total)

    async def fetch(_request):
        raise AssertionError("not used")

    spec = AdapterSpec(name="test:rows", version="r1", kinds=("database",),
                       outputs=("short_lines", "fill_rate"), contract=FILL_RATE_CONTRACT,
                       limits=SourceLimits(timeout_seconds=1), fetch=fetch, rows=read)
    return spec, request


def _row(key, expected, picked, *, at="2026-12-21T09:00:00+00:00", company="701",
         warehouse="BRI"):
    return {"key": key, "expected": expected, "picked": picked, "at": at, "company": company,
            "warehouse": warehouse}


@pytest.mark.parametrize("output, rows, total", [
    # GOOD is 90% fill (bread 10/8, milk 10/12); two lines picked in full contradict it
    ("fill_rate", (_row("A", "10", "10"), _row("B", "10", "12")), 2),
    # one short line but the list shows one unit short where the figure has two
    ("short_lines", (_row("A", "10", "9"),), 1),
])
async def test_j3_a_complete_list_must_give_the_same_figure(output, rows, total):
    from app.services.source_adapters.contract import AdapterUnavailable

    spec, request = _rows_gate(rows, total)
    with pytest.raises(AdapterUnavailable) as down:
        await source_adapters.run_rows_spec(spec, request, output, 5)
    assert down.value.reason == "contract_broken"


async def test_j3_one_line_listed_twice_is_refused():
    from datetime import datetime
    from decimal import Decimal

    from app.services.report_builders import fill_rate
    from app.services.source_adapters.contract import AdapterUnavailable

    # a record with two short lines (10/8 each), and a list naming the same line twice
    two_short = fill_rate.report_from_lines(
        [fill_rate.PickLineFact(Decimal(10), Decimal(8))] * 2, site_id="BRI",
        start=datetime(2026, 12, 21), end=datetime(2026, 12, 22)).to_record()
    spec, request = _rows_gate((_row("A", "10", "8"), _row("A", "10", "8")), 2, two_short)
    with pytest.raises(AdapterUnavailable) as down:
        await source_adapters.run_rows_spec(spec, request, "short_lines", 5)
    assert "twice" in str(down.value)


@pytest.mark.parametrize("rows", [
    (_row("A", "10", "8", at="2026-12-22T00:00:00+00:00"),),              # at the excluded end
    (_row("A", "10", "8", company="702"),),                               # another company
    (_row("A", "10", "8", warehouse="LON"),),                             # another warehouse
])
async def test_j3_rows_are_unique_in_scope_and_in_the_window(rows):
    from app.services.source_adapters.contract import AdapterUnavailable

    spec, request = _rows_gate(rows, len(rows))
    with pytest.raises(AdapterUnavailable) as down:
        await source_adapters.run_rows_spec(spec, request, "short_lines", 5)
    assert down.value.reason == "contract_broken"


async def test_j3_a_missing_row_collection_is_a_refusal():
    from app.services.source_adapters.contract import AdapterUnavailable

    spec, request = _rows_gate(None, 1)
    with pytest.raises(AdapterUnavailable) as down:
        await source_adapters.run_rows_spec(spec, request, "short_lines", 5)
    assert down.value.reason == "contract_broken"


async def test_j3_a_complete_matching_list_passes():
    spec, request = _rows_gate((_row("BREAD", "10", "8"),), 1)
    assert (await source_adapters.run_rows_spec(spec, request, "short_lines", 5)).total == 1


# ---- Codex's fourth review of step J part 1, 22 Dec 2026 ----

async def test_j4_a_cut_list_cannot_show_more_than_its_figure():
    from datetime import datetime
    from decimal import Decimal

    from app.services.report_builders import fill_rate
    from app.services.source_adapters.contract import AdapterUnavailable

    # two short lines, two units short in all; a one-row preview showing three units short
    two_short = fill_rate.report_from_lines(
        [fill_rate.PickLineFact(Decimal(10), Decimal(9))] * 2, site_id="BRI",
        start=datetime(2026, 12, 21), end=datetime(2026, 12, 22)).to_record()
    spec, request = _rows_gate((_row("A", "10", "7"),), 2, two_short)
    with pytest.raises(AdapterUnavailable) as down:
        await source_adapters.run_rows_spec(spec, request, "short_lines", 1)
    assert "units_short than its figure" in str(down.value)


async def test_j4_flags_must_agree_with_the_quantities_and_counts():
    from app.services.source_adapters.contract import (
        AdapterUnavailable, SourceFacts, SourceLimits)
    from tests.test_source_connectors_chunk414 import GOOD, _gate, _spec

    spec, request = _rows_gate(({**_row("BREAD", "10", "8"), "is_short": False},), 1)
    with pytest.raises(AdapterUnavailable):
        await source_adapters.run_rows_spec(spec, request, "short_lines", 5)
    unknown = {**GOOD, "pick_lines": 3, "lines_unknown": 1}

    async def claims_complete(_request):
        return SourceFacts(record=unknown, is_complete=True)

    with pytest.raises(AdapterUnavailable) as down:
        await _gate(_spec(claims_complete, limits=SourceLimits(timeout_seconds=1)))
    assert down.value.reason == "contract_broken"


async def test_j4_a_malformed_row_key_is_a_refusal():
    from app.services.source_adapters.contract import AdapterUnavailable

    spec, request = _rows_gate(({**_row("A", "10", "8"), "key": ["A", "B"]},), 1)
    with pytest.raises(AdapterUnavailable) as down:
        await source_adapters.run_rows_spec(spec, request, "short_lines", 5)
    assert down.value.reason == "contract_broken"


# ---- Codex's fifth review of step J part 1, 22 Dec 2026 ----

@pytest.mark.parametrize("limit", [5, 1])
async def test_j5_a_short_list_cannot_order_more_than_the_figure(limit):
    from app.services.source_adapters.contract import AdapterUnavailable

    # GOOD orders 20 units in all; a short line of 25 ordered, 23 picked keeps the shortage (2)
    # but orders more than the whole figure
    spec, request = _rows_gate((_row("A", "25", "23"),), 1)
    with pytest.raises(AdapterUnavailable) as down:
        await source_adapters.run_rows_spec(spec, request, "short_lines", limit)
    assert "units_expected" in str(down.value)


async def test_j5_an_empty_short_flag_is_valid_only_for_an_unknown_line():
    from app.services.source_adapters.contract import AdapterUnavailable

    spec, request = _rows_gate(({**_row("BREAD", "10", "8"), "is_short": None},), 1)
    with pytest.raises(AdapterUnavailable):
        await source_adapters.run_rows_spec(spec, request, "short_lines", 5)


async def test_j6_a_truly_cut_short_list_cannot_order_more_than_the_figure():
    from datetime import datetime
    from decimal import Decimal

    from app.services.report_builders import fill_rate
    from app.services.source_adapters.contract import AdapterUnavailable

    # two short lines of 10 ordered (20 in all); one row of 25 ordered shown out of two
    two_short = fill_rate.report_from_lines(
        [fill_rate.PickLineFact(Decimal(10), Decimal(9))] * 2, site_id="BRI",
        start=datetime(2026, 12, 21), end=datetime(2026, 12, 22)).to_record()
    spec, request = _rows_gate((_row("A", "25", "24"),), 2, two_short)
    with pytest.raises(AdapterUnavailable) as down:
        await source_adapters.run_rows_spec(spec, request, "short_lines", 1)
    assert "units_expected" in str(down.value)
