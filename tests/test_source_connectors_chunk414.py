"""Chunk 414 (Gate 2 chunk N): the source connector boundary (plan C10).

Every adapter is run through one gate (`source_adapters.run`): a time limit, a contract check of
the canonical fields, freshness and coverage. A database adapter reads approved queries only; a
read-only vendor API adapter follows pagination to the end, validates and normalises each record,
and is published as a second binding of the same fill-rate metric without any change to the
classifier, the agent registry, the orchestrator or the metric's formula. Every answer records
the metric, mapping and source versions (C6).
"""

import asyncio
import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from sqlalchemy import delete, text

from app.config.database import async_session
from app.persistence.models.business_dictionary import DictionaryMapping, DictionarySource
from app.services import source_adapters
from app.services.business_dictionary import mappings
from app.services.business_dictionary.mappings import MappingDraft
from app.services.report_builders import fill_rate
from app.services.source_adapters import database, vendor_api
from app.services.source_adapters.canonical import FILL_RATE_CONTRACT
from app.services.source_adapters.contract import (
    AdapterSpec,
    AdapterUnavailable,
    SourceFacts,
    SourceLimits,
    SourceRequest,
)
from tests import test_metric_tool_chunk413 as chunk413
from tests.test_metric_tool_chunk413 import BRIGHTON, CC, DAY, KEY, NOW, OWNER, _ask

served = chunk413.served  # the step M fixture: fill rate published and mapped to the WMS

UTC = timezone.utc
START = datetime(2026, 12, 21, tzinfo=UTC)
END = START + timedelta(days=1)
GOOD = fill_rate.report_from_lines(
    [fill_rate.PickLineFact(expected=Decimal(10), picked=Decimal(8)),
     fill_rate.PickLineFact(expected=Decimal(10), picked=Decimal(12))],
    site_id="BRI", start=START, end=END).to_record()


def _request(**changes) -> SourceRequest:
    base = dict(customer_code=CC, site="BRI", places=(("701", "BRI"),), start=START, end=END,
                now=END + timedelta(hours=1), session_factory=async_session)
    return SourceRequest(**{**base, **changes})


def _spec(fetch, **changes) -> AdapterSpec:
    base = dict(name="test:spec", version="t1", kinds=("database",), outputs=("fill_rate",),
                contract=FILL_RATE_CONTRACT, limits=SourceLimits(timeout_seconds=1), fetch=fetch)
    return AdapterSpec(**{**base, **changes})


async def _gate(spec: AdapterSpec, **request):
    return await source_adapters.run_spec(spec, _request(**request))


# ---- the canonical arithmetic is shared, never copied ----

def test_lines_give_the_builders_figures():
    assert (GOOD["fill_rate"], GOOD["lines_in_full_rate"]) == (0.9, 0.5)
    assert (GOOD["short_lines"], GOOD["units_short"], GOOD["units_over"]) == (1, "2", "2")
    unknown = fill_rate.report_from_lines(
        [fill_rate.PickLineFact(expected=None, picked=Decimal(3))],
        site_id="BRI", start=START, end=END)
    assert unknown.fill_rate is None and unknown.lines_unknown == 1 and not unknown.is_complete


# ---- the gate every adapter passes ----

async def test_a_record_breaking_the_contract_is_unavailable_never_a_number():
    for broken in ({**GOOD, "fill_rate": 1.3}, {k: v for k, v in GOOD.items() if k != "pick_lines"},
                   {**GOOD, "pick_lines": "two"}, {**GOOD, "short_lines": 5}):
        async def fetch(_request, record=broken):
            return SourceFacts(record=record, is_complete=True)

        with pytest.raises(AdapterUnavailable) as down:
            await _gate(_spec(fetch))
        assert down.value.reason == "contract_broken"


async def test_a_slow_source_times_out():
    async def fetch(_request):
        await asyncio.sleep(5)

    with pytest.raises(AdapterUnavailable) as down:
        await _gate(_spec(fetch, limits=SourceLimits(timeout_seconds=0.05)))
    assert down.value.reason == "timed_out"


async def test_stale_data_is_refused_and_fresh_data_carries_its_time():
    fresh_at = END - timedelta(minutes=5)

    async def fetch(request):
        return SourceFacts(record=GOOD, is_complete=True, fresh_at=request.now - timedelta(days=2))

    limits = SourceLimits(timeout_seconds=1, max_staleness=timedelta(hours=6))
    with pytest.raises(AdapterUnavailable) as down:
        await _gate(_spec(fetch, limits=limits))
    assert down.value.reason == "stale"

    async def fresh(_request):
        return SourceFacts(record=GOOD, is_complete=True, fresh_at=fresh_at)

    result = await _gate(_spec(fresh, limits=limits))
    assert result.fresh_at == fresh_at and result.adapter_version == "t1"


async def test_a_window_the_source_holds_no_history_for_is_refused():
    async def fetch(_request):
        return SourceFacts(record=GOOD, is_complete=True, covered_from=START + timedelta(hours=1))

    with pytest.raises(AdapterUnavailable) as down:
        await _gate(_spec(fetch))
    assert down.value.reason == "no_history"


# ---- the database adapter: approved queries only ----

# two companies share warehouse BRI; the scope reads company 701's only (first review of step N)
VALUES = text(
    "SELECT t.expected, t.picked FROM (VALUES (10, 8, '701', 'BRI'), (10, 12, '701', 'BRI'), "
    "(10, 0, '702', 'BRI')) AS t(expected, picked, company, warehouse) "
    "JOIN unnest(CAST(:warehouses AS text[]), CAST(:companies AS text[])) AS s(warehouse, company) "
    "ON t.warehouse = s.warehouse AND (s.company IS NULL OR t.company = s.company) "
    "WHERE CAST(:customer_code AS text) IS NOT NULL")


async def test_the_database_adapter_runs_its_approved_query_within_its_row_limit():
    query = database.ApprovedQuery(name="test:values", version="q1", sql=VALUES,
                                   to_facts=database.pick_lines_to_fill_rate)
    result = await _gate(database.spec_of(query, outputs=("fill_rate",)))
    assert result.record["fill_rate"] == 0.9 and result.adapter_version == "q1"
    small = database.spec_of(query, outputs=("fill_rate",),
                             limits=SourceLimits(timeout_seconds=1, max_rows=1))
    with pytest.raises(AdapterUnavailable) as down:
        await _gate(small)
    assert down.value.reason == "partial"


# ---- the vendor API adapter ----

def _line(n: int, status: str, ordered, picked, *, site="V-BRI", at=None,
          company="701") -> dict:
    return {"line_id": f"L{n}", "status": status, "ordered_qty": ordered, "picked_qty": picked,
            "site": site, "company": company,
            "completed_at": (at or START + timedelta(hours=2)).isoformat()}


class FakeVendor:
    """A read-only vendor that serves pages of pick lines and records what it was asked."""

    def __init__(self, pages: list[list[dict]], *, as_of=None, history_from="2026-01-01"):
        self.pages, self.asked = pages, []
        # current data by default: a vendor whose data stops before the window ends does not
        # cover it (see the no-history test)
        self.as_of = as_of or (datetime.now(UTC) - timedelta(minutes=10)).isoformat()
        self.history_from = history_from

    async def get(self, endpoint: str, params: dict) -> dict:
        self.asked.append((endpoint, dict(params)))
        page = int(params.get("cursor") or 0)
        return {"as_of": self.as_of, "history_from": self.history_from,
                "items": self.pages[page],
                "next_cursor": str(page + 1) if page + 1 < len(self.pages) else None}


def _connect(monkeypatch, vendor: FakeVendor, account: str = "acct-bri", site: str = "V-BRI",
             filters_by_company: bool = True):
    def connection_for(customer_code: str, site_id: str):
        assert (customer_code, site_id) == (CC, "BRI")
        return vendor_api.VendorConnection(client=vendor, account=account, vendor_site=site,
                                           filters_by_company=filters_by_company)

    monkeypatch.setattr(vendor_api, "connection_for", connection_for)


async def _vendor(**request):
    return await source_adapters.run(vendor_api.PICK_LINES, CC, "BRI", (("701", "BRI"),),
                                     START, END, now=END + timedelta(hours=1),
                                     session_factory=async_session, **request)


async def test_pages_are_followed_to_the_end_and_normalised(monkeypatch):
    vendor = FakeVendor([[_line(1, "PICKED_SHORT", 10, 8)], [_line(2, "PICKED_OVER", 10, 12)],
                         [_line(3, "AWAITING", None, 0)]])
    _connect(monkeypatch, vendor)
    result = await _vendor()
    assert result.record["fill_rate"] == 0.9 and result.record["lines_unknown"] == 1
    assert result.is_complete is False and result.adapter_version == vendor_api.VERSION
    # the endpoint, the account and the window are chosen by code, never by the model
    assert {endpoint for endpoint, _ in vendor.asked} == {vendor_api.ENDPOINT}
    assert vendor.asked[0][1]["account"] == "acct-bri"
    assert vendor.asked[0][1]["from"] == START.isoformat()


async def test_pagination_cut_by_the_page_limit_is_partial_never_a_smaller_number(monkeypatch):
    pages = [[_line(n, "PICKED_FULL", 1, 1)] for n in range(vendor_api.LIMITS.max_pages + 1)]
    _connect(monkeypatch, FakeVendor(pages))
    with pytest.raises(AdapterUnavailable) as down:
        await _vendor()
    assert down.value.reason == "partial"


async def test_a_record_seen_twice_counts_once_and_a_conflict_refuses(monkeypatch):
    same = _line(1, "PICKED_SHORT", 10, 8)
    _connect(monkeypatch, FakeVendor([[same], [same, _line(2, "PICKED_OVER", 10, 12)]]))
    assert (await _vendor()).record["pick_lines"] == 2
    _connect(monkeypatch, FakeVendor([[same], [_line(1, "PICKED_FULL", 10, 10)]]))
    with pytest.raises(AdapterUnavailable) as down:
        await _vendor()
    assert down.value.reason == "contract_broken"


@pytest.mark.parametrize("bad", [
    _line(1, "LOST_IN_TRANSIT", 10, 8),                       # a status not in the mapping
    _line(1, "PICKED_SHORT", "ten", 8),                       # a quantity that is not a number
    _line(1, "PICKED_SHORT", 10, 8, site="V-LON"),            # another site's record
    _line(1, "PICKED_SHORT", 10, 8, at=END + timedelta(hours=1)),  # outside the window
    {"line_id": "L1", "status": "PICKED_SHORT"},              # fields missing
])
async def test_a_response_outside_the_contract_is_refused(monkeypatch, bad):
    _connect(monkeypatch, FakeVendor([[bad]]))
    with pytest.raises(AdapterUnavailable) as down:
        await _vendor()
    assert down.value.reason == "contract_broken"


async def test_a_vendor_without_history_for_the_window_is_refused(monkeypatch):
    _connect(monkeypatch, FakeVendor([[_line(1, "PICKED_FULL", 1, 1)]],
                                     history_from=str((END + timedelta(days=1)).date())))
    with pytest.raises(AdapterUnavailable) as down:
        await _vendor()
    assert down.value.reason == "no_history"


async def test_a_customer_without_a_vendor_account_is_unavailable():
    with pytest.raises(AdapterUnavailable) as down:
        await _vendor()
    assert down.value.reason == "no_vendor_account"


def test_the_vendor_adapter_may_back_only_an_api_source():
    assert source_adapters.ADAPTER_KINDS[vendor_api.PICK_LINES] == ("api",)
    assert source_adapters.supplies(vendor_api.PICK_LINES, "fill_rate")


# ---- a second binding, published with no other change ----

async def _publish_vendor_binding(precedence: int):
    await mappings.add_source("vendor_414", kind="api", adapter=vendor_api.PICK_LINES,
                              description="Vendor pick-line events (read-only)", by=OWNER,
                              now=NOW)
    version = await mappings.create_draft(MappingDraft(
        metric_key=KEY, source_key="vendor_414", customer_code=CC, precedence=precedence),
        by=OWNER, now=NOW)
    await mappings.approve(CC, KEY, "vendor_414", version, by=OWNER, now=NOW)
    await mappings.publish(CC, KEY, "vendor_414", version, by=OWNER, now=NOW)


@pytest.fixture
async def vendor_bound(served):
    yield
    async with async_session() as db:
        await db.execute(delete(DictionaryMapping).where(
            DictionaryMapping.source_key == "vendor_414"))
        await db.execute(delete(DictionarySource).where(
            DictionarySource.source_key == "vendor_414"))
        await db.commit()


async def test_a_vendor_published_first_serves_the_metric_through_the_same_tool(
        monkeypatch, vendor_bound):
    # the WMS mapping holds precedence 1; the owner publishes the vendor as precedence 0
    await _publish_vendor_binding(precedence=0)
    vendor = FakeVendor([[_line(1, "PICKED_SHORT", 10, 5,
                                at=datetime.combine(DAY, datetime.min.time(), UTC)
                                + timedelta(hours=10))]])
    _connect(monkeypatch, vendor)
    out = await _ask(BRIGHTON, metric=KEY, start=str(DAY), end=str(DAY))
    assert out["value"] == pytest.approx(0.5)
    assert out["source"]["key"] == "vendor_414" and out["source"]["mapping_version"] == 1
    assert out["source"]["adapter"] == vendor_api.PICK_LINES
    assert out["source"]["adapter_version"] == vendor_api.VERSION
    assert out["source"]["fresh_at"] == vendor.as_of
    assert out["metric"]["version"] == 1


async def test_a_vendor_that_cannot_answer_gives_no_number_and_no_silent_fallback(vendor_bound):
    await _publish_vendor_binding(precedence=0)
    out = await _ask(BRIGHTON, metric=KEY, start=str(DAY), end=str(DAY))
    assert out["unsupported"] == "source_unavailable" and "value" not in out
    assert "no_vendor_account" in out["detail"]


def test_the_classifier_registry_and_orchestrator_do_not_know_the_vendor():
    import pathlib

    root = pathlib.Path(__file__).resolve().parents[1] / "app" / "agent"
    for path in root.rglob("*.py"):
        assert "vendor_api" not in path.read_text(), path
    assert json.dumps(list(source_adapters.ADAPTERS))  # the adapters are data, by name


async def test_data_that_stops_before_the_window_ends_does_not_cover_it(monkeypatch):
    _connect(monkeypatch, FakeVendor([[_line(1, "PICKED_FULL", 1, 1)]],
                                     as_of=(END - timedelta(minutes=10)).isoformat()))
    with pytest.raises(AdapterUnavailable) as down:
        await _vendor()
    assert down.value.reason == "no_history"


# ---- Codex's first review of step N, 22 Dec 2026 ----

async def test_n1_the_database_read_binds_company_and_warehouse_pairs():
    query = database.ApprovedQuery(name="test:values", version="q1", sql=VALUES,
                                   to_facts=database.pick_lines_to_fill_rate)
    # company 702's empty Brighton line is never counted for a person reading company 701
    result = await _gate(database.spec_of(query, outputs=("fill_rate",)))
    assert result.record["pick_lines"] == 2 and result.record["fill_rate"] == 0.9


def test_n1_a_query_that_cannot_enforce_the_scope_is_refused_when_built():
    blind = database.ApprovedQuery(
        name="test:blind", version="q1",
        sql=text("SELECT 10 AS expected, 8 AS picked WHERE :warehouses IS NOT NULL"),
        to_facts=database.pick_lines_to_fill_rate)
    with pytest.raises(ValueError):
        database.spec_of(blind, outputs=("fill_rate",))


async def test_n1_the_vendor_is_asked_for_the_site_and_companies_and_held_to_them(monkeypatch):
    vendor = FakeVendor([[_line(1, "PICKED_SHORT", 10, 8)]])
    _connect(monkeypatch, vendor)
    await _vendor()
    assert vendor.asked[0][1]["site"] == "V-BRI" and vendor.asked[0][1]["companies"] == "701"
    _connect(monkeypatch, FakeVendor([[_line(1, "PICKED_SHORT", 10, 8, company="702")]]))
    with pytest.raises(AdapterUnavailable) as down:
        await _vendor()
    assert down.value.reason == "contract_broken"


async def test_n1_a_vendor_that_cannot_filter_companies_is_refused_before_reading(monkeypatch):
    vendor = FakeVendor([[_line(1, "PICKED_SHORT", 10, 8)]])
    _connect(monkeypatch, vendor, filters_by_company=False)
    with pytest.raises(AdapterUnavailable) as down:
        await _vendor()
    assert down.value.reason == "scope_unenforceable" and vendor.asked == []


async def test_n1_pages_from_different_snapshots_are_refused(monkeypatch):
    vendor = FakeVendor([[_line(1, "PICKED_SHORT", 10, 8)], [_line(2, "PICKED_FULL", 1, 1)]])
    late = (datetime.now(UTC) - timedelta(minutes=1)).isoformat()
    original = vendor.get

    async def drifting(endpoint, params):
        page = await original(endpoint, params)
        return {**page, "as_of": late} if params.get("cursor") else page

    vendor.get = drifting
    _connect(monkeypatch, vendor)
    with pytest.raises(AdapterUnavailable) as down:
        await _vendor()
    assert down.value.reason == "contract_broken"


async def test_n1_query_time_is_not_shown_as_data_freshness():
    query = database.ApprovedQuery(name="test:values", version="q1", sql=VALUES,
                                   to_facts=database.pick_lines_to_fill_rate)
    result = await _gate(database.spec_of(query, outputs=("fill_rate",)))
    assert result.fresh_at is None and result.read_at == _request().now


async def test_n1_today_is_served_through_a_fresh_watermark_and_the_future_refused(monkeypatch):
    now = datetime.now(UTC)
    today = datetime(now.year, now.month, now.day, tzinfo=UTC)
    at = max(today, now - timedelta(hours=1))
    vendor = FakeVendor([[_line(1, "PICKED_SHORT", 10, 8, at=at)]],
                        as_of=(now - timedelta(minutes=5)).isoformat())
    _connect(monkeypatch, vendor)
    result = await source_adapters.run(vendor_api.PICK_LINES, CC, "BRI", (("701", "BRI"),),
                                       today, today + timedelta(days=1), now=now,
                                       session_factory=async_session)
    assert result.record["pick_lines"] == 1
    with pytest.raises(AdapterUnavailable) as down:
        await source_adapters.run(vendor_api.PICK_LINES, CC, "BRI", (("701", "BRI"),),
                                  today + timedelta(days=1), today + timedelta(days=2), now=now,
                                  session_factory=async_session)
    assert down.value.reason == "future_window"


async def test_n1_upstream_failures_and_malformed_responses_are_plain_refusals(monkeypatch):
    class Down:
        async def get(self, endpoint, params):
            raise ConnectionError("connect to vendor.example failed with token abc123")

    _connect(monkeypatch, Down())
    with pytest.raises(AdapterUnavailable) as down:
        await _vendor()
    assert down.value.reason == "upstream_failed" and "abc123" not in str(down.value)
    _connect(monkeypatch, FakeVendor([[{**_line(1, "PICKED_SHORT", 10, 8), "status": ["X"]}]]))
    with pytest.raises(AdapterUnavailable) as down:
        await _vendor()
    assert down.value.reason == "contract_broken"


@pytest.mark.parametrize("bad", [
    _line(1, "PICKED_FULL", 10, 8),                            # status contradicts quantities
    _line(1, "PICKED_SHORT", 10, 12),
    {**_line(1, "PICKED_SHORT", 10, 8), "line_id": None},      # no identity
    _line(1, "PICKED_SHORT", "NaN", 8),                        # not finite
])
async def test_n1_records_that_contradict_the_definition_are_refused(monkeypatch, bad):
    _connect(monkeypatch, FakeVendor([[bad]]))
    with pytest.raises(AdapterUnavailable) as down:
        await _vendor()
    assert down.value.reason == "contract_broken"


async def test_n1_rates_must_agree_with_their_supporting_facts():
    async def fetch(_request):
        return SourceFacts(record={**GOOD, "fill_rate": 1.0}, is_complete=True)

    with pytest.raises(AdapterUnavailable) as down:
        await _gate(_spec(fetch))
    assert down.value.reason == "contract_broken"


async def test_n1_repeated_records_count_against_the_work_limit(monkeypatch):
    same = _line(1, "PICKED_SHORT", 10, 8)
    _connect(monkeypatch, FakeVendor([[same] * (vendor_api.LIMITS.max_rows + 1)]))
    with pytest.raises(AdapterUnavailable) as down:
        await _vendor()
    assert down.value.reason == "partial"


async def test_n1_a_query_without_its_own_limit_is_still_bounded_in_the_database():
    query = database.ApprovedQuery(name="test:values", version="q1", sql=VALUES,
                                   to_facts=database.pick_lines_to_fill_rate)
    small = database.spec_of(query, outputs=("fill_rate",),
                             limits=SourceLimits(timeout_seconds=1, max_rows=1))
    with pytest.raises(AdapterUnavailable) as down:
        await _gate(small)
    assert down.value.reason == "partial"
    assert "LIMIT" in str(database.bounded(VALUES)).upper()


async def test_n1_the_wms_and_the_vendor_give_one_figure_for_the_same_lines(monkeypatch,
                                                                            vendor_bound):
    wms = await _ask(BRIGHTON, metric=KEY, start=str(DAY), end=str(DAY))
    await _publish_vendor_binding(precedence=0)
    noon = datetime.combine(DAY, datetime.min.time(), UTC) + timedelta(hours=10)
    _connect(monkeypatch, FakeVendor([[_line(1, "PICKED_SHORT", 10, 8, at=noon),
                                       _line(2, "PICKED_OVER", 10, 12, at=noon)]]))
    vendor = await _ask(BRIGHTON, metric=KEY, start=str(DAY), end=str(DAY))
    assert vendor["source"]["key"] == "vendor_414" and wms["source"]["key"] == "wms_413"
    assert vendor["value"] == wms["value"] == pytest.approx(0.9)
    for field in ("pick_lines", "units_expected", "lines_in_full", "units_over"):
        assert vendor["evidence"][field] == wms["evidence"][field], field
