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
    # no unit was given for either line, so both quantities are "unknown" (chunk 419)
    assert (GOOD["short_lines"], GOOD["units_short"], GOOD["units_over"]) == (
        1, {"unknown": "2"}, {"unknown": "2"})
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

# the approved query only exposes its rows; the adapter binds the tenant, the (company,
# warehouse) pairs and the window itself (second review of step N). Company 702 shares warehouse
# BRI, another tenant has the same codes, and one line falls outside the window.
VALUES = text(
    "SELECT * FROM (VALUES "
    f"('{CC}', '701', 'BRI', TIMESTAMPTZ '2026-12-21 08:00+00', 10, 8), "
    f"('{CC}', '701', 'BRI', TIMESTAMPTZ '2026-12-21 09:00+00', 10, 12), "
    f"('{CC}', '702', 'BRI', TIMESTAMPTZ '2026-12-21 09:00+00', 10, 0), "
    "('another-tenant', '701', 'BRI', TIMESTAMPTZ '2026-12-21 09:00+00', 10, 0), "
    f"('{CC}', '701', 'BRI', TIMESTAMPTZ '2026-12-22 09:00+00', 10, 0)"
    ") AS t(customer_code, company, warehouse, at, expected, picked)")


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
          company="701", warehouse="BRI", uom=None) -> dict:
    return {"line_id": f"L{n}", "status": status, "ordered_qty": ordered, "picked_qty": picked,
            "uom": uom, "site": site, "company": company, "warehouse": warehouse,
            "completed_at": (at or START + timedelta(hours=2)).isoformat()}


class FakeVendor:
    """A read-only vendor that serves pages of pick lines and records what it was asked."""

    def __init__(self, pages: list[list[dict]], *, as_of=None, history_from="2026-01-01"):
        self.pages, self.asked = pages, []
        # by default the data reaches 30 minutes past the window, 30 minutes before the tests'
        # clock (END + 1 hour); the tests through the metrics tool run on the real clock and
        # pass a recent time (_recent)
        self.as_of = as_of or (END + timedelta(minutes=30)).isoformat()
        self.history_from = history_from

    async def get(self, endpoint: str, params: dict, *, max_bytes: int) -> bytes:
        self.asked.append((endpoint, dict(params)))
        self.max_bytes = max_bytes
        page = int(params.get("cursor") or 0)
        return json.dumps(self.body(page)).encode()

    def body(self, page: int) -> dict:
        return {"as_of": self.as_of, "history_from": self.history_from,
                "items": self.pages[page],
                "next_cursor": str(page + 1) if page + 1 < len(self.pages) else None}


def _recent() -> str:
    """A watermark ten minutes before the real clock, for reads through the metrics tool."""
    return (datetime.now(UTC) - timedelta(minutes=10)).isoformat()


def _connect(monkeypatch, vendor: FakeVendor, account: str = "acct-bri", site: str = "V-BRI",
             filters_by_pair: bool = True):
    def connection_for(customer_code: str, site_id: str):
        assert (customer_code, site_id) == (CC, "BRI")
        return vendor_api.VendorConnection(client=vendor, account=account, vendor_site=site,
                                           warehouses=frozenset({"BRI"}),
                                           filters_by_pair=filters_by_pair)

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
                                + timedelta(hours=10))]], as_of=_recent())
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


def test_n1_a_query_that_binds_its_own_parameters_is_refused_when_built():
    # the scope is the adapter's to bind; a query with its own parameters could bind it wrongly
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
    assert vendor.asked[0][1]["site"] == "V-BRI"
    assert json.loads(vendor.asked[0][1]["pairs"]) == [["701", "BRI"]]
    _connect(monkeypatch, FakeVendor([[_line(1, "PICKED_SHORT", 10, 8, company="702")]]))
    with pytest.raises(AdapterUnavailable) as down:
        await _vendor()
    assert down.value.reason == "contract_broken"


async def test_n1_a_vendor_that_cannot_filter_companies_is_refused_before_reading(monkeypatch):
    vendor = FakeVendor([[_line(1, "PICKED_SHORT", 10, 8)]])
    _connect(monkeypatch, vendor, filters_by_pair=False)
    with pytest.raises(AdapterUnavailable) as down:
        await _vendor()
    assert down.value.reason == "scope_unenforceable" and vendor.asked == []


async def test_n1_pages_from_different_snapshots_are_refused(monkeypatch):
    vendor = FakeVendor([[_line(1, "PICKED_SHORT", 10, 8)], [_line(2, "PICKED_FULL", 1, 1)]])
    late = (datetime.now(UTC) - timedelta(minutes=1)).isoformat()
    original = vendor.body
    vendor.body = lambda page: {**original(page), "as_of": late} if page else original(page)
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
    now = START + timedelta(hours=12)                       # 21 Dec, noon
    vendor = FakeVendor([[_line(1, "PICKED_SHORT", 10, 8, at=START + timedelta(hours=9))]],
                        as_of=(now - timedelta(minutes=5)).isoformat())
    _connect(monkeypatch, vendor)
    result = await source_adapters.run(vendor_api.PICK_LINES, CC, "BRI", (("701", "BRI"),),
                                       START, END, now=now, session_factory=async_session)
    assert result.record["pick_lines"] == 1
    with pytest.raises(AdapterUnavailable) as down:
        await source_adapters.run(vendor_api.PICK_LINES, CC, "BRI", (("701", "BRI"),),
                                  END, END + timedelta(days=1), now=now,
                                  session_factory=async_session)
    assert down.value.reason == "future_window"


async def test_n1_upstream_failures_and_malformed_responses_are_plain_refusals(monkeypatch):
    class Down:
        async def get(self, endpoint, params, *, max_bytes):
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
    assert "LIMIT :row_limit" in str(database.bounded(VALUES))


async def test_n1_the_wms_and_the_vendor_give_one_figure_for_the_same_lines(monkeypatch,
                                                                            vendor_bound):
    wms = await _ask(BRIGHTON, metric=KEY, start=str(DAY), end=str(DAY))
    await _publish_vendor_binding(precedence=0)
    noon = datetime.combine(DAY, datetime.min.time(), UTC) + timedelta(hours=10)
    _connect(monkeypatch, FakeVendor([[_line(1, "PICKED_SHORT", 10, 8, at=noon),
                                       _line(2, "PICKED_OVER", 10, 12, at=noon)]],
                                     as_of=_recent()))
    vendor = await _ask(BRIGHTON, metric=KEY, start=str(DAY), end=str(DAY))
    assert vendor["source"]["key"] == "vendor_414" and wms["source"]["key"] == "wms_413"
    assert vendor["value"] == wms["value"] == pytest.approx(0.9)
    for field in ("pick_lines", "units_expected", "lines_in_full", "units_over"):
        assert vendor["evidence"][field] == wms["evidence"][field], field


# ---- Codex's second review of step N, 22 Dec 2026 ----

async def test_n2_the_database_adapter_binds_tenant_pairs_and_window_itself():
    query = database.ApprovedQuery(name="test:values", version="q1", sql=VALUES,
                                   to_facts=database.pick_lines_to_fill_rate)
    spec = database.spec_of(query, outputs=("fill_rate",))
    result = await _gate(spec)
    # 701's two lines on 21 Dec only: not 702's, not the other tenant's, not 22 Dec's
    assert result.record["pick_lines"] == 2 and result.record["fill_rate"] == 0.9
    every = await _gate(spec, places=((None, "BRI"),))
    assert every.record["pick_lines"] == 3                  # 702's line too, same tenant
    # the other tenant reads its own line only
    assert (await _gate(spec, customer_code="another-tenant")).record["pick_lines"] == 1


async def test_n2_a_watermark_before_the_window_is_no_coverage_not_a_zero(monkeypatch):
    now = START + timedelta(minutes=3)                       # just after midnight
    _connect(monkeypatch, FakeVendor([[]], as_of=(START - timedelta(minutes=2)).isoformat()))
    with pytest.raises(AdapterUnavailable) as down:
        await source_adapters.run(vendor_api.PICK_LINES, CC, "BRI", (("701", "BRI"),),
                                  START, END, now=now, session_factory=async_session)
    assert down.value.reason == "no_history"


async def test_n2_a_watermark_in_the_future_is_refused(monkeypatch):
    now = START + timedelta(hours=12)
    _connect(monkeypatch, FakeVendor([[]], as_of=(now + timedelta(hours=1)).isoformat()))
    with pytest.raises(AdapterUnavailable) as down:
        await source_adapters.run(vendor_api.PICK_LINES, CC, "BRI", (("701", "BRI"),),
                                  START, END, now=now, session_factory=async_session)
    assert down.value.reason == "contract_broken"


async def test_n2_a_record_after_the_watermark_is_refused(monkeypatch):
    now = START + timedelta(hours=12)
    as_of = now - timedelta(hours=1)
    _connect(monkeypatch, FakeVendor([[_line(1, "PICKED_SHORT", 10, 8,
                                             at=as_of + timedelta(minutes=30))]],
                                     as_of=as_of.isoformat()))
    with pytest.raises(AdapterUnavailable) as down:
        await source_adapters.run(vendor_api.PICK_LINES, CC, "BRI", (("701", "BRI"),),
                                  START, END, now=now, session_factory=async_session)
    assert down.value.reason == "contract_broken"


@pytest.mark.parametrize("cursor", ["missing", "", 7])
async def test_n2_a_page_must_say_explicitly_whether_another_follows(monkeypatch, cursor):
    vendor = FakeVendor([[_line(1, "PICKED_SHORT", 10, 8)]])
    original = vendor.body

    def body(page):
        out = dict(original(page))
        if cursor == "missing":
            del out["next_cursor"]
        else:
            out["next_cursor"] = cursor
        return out

    vendor.body = body
    _connect(monkeypatch, vendor)
    with pytest.raises(AdapterUnavailable) as down:
        await _vendor()
    assert down.value.reason == "contract_broken"


def test_n2_infinite_quantities_and_impossible_units_break_the_contract():
    from app.services.source_adapters.contract import FieldRule

    assert FieldRule("quantity").problem("Infinity") == "not a finite quantity"
    assert FILL_RATE_CONTRACT.consistency({**GOOD, "units_short": "30",
                                           "fill_rate": 0.0}) is not None


async def test_n2_a_negative_quantity_from_a_query_refuses_the_read():
    negative = text(
        f"SELECT * FROM (VALUES ('{CC}', '701', 'BRI', TIMESTAMPTZ '2026-12-21 08:00+00', 10, -1)"
        ") AS t(customer_code, company, warehouse, at, expected, picked)")
    query = database.ApprovedQuery(name="test:negative", version="q1", sql=negative,
                                   to_facts=database.pick_lines_to_fill_rate)
    with pytest.raises(AdapterUnavailable) as down:
        await _gate(database.spec_of(query, outputs=("fill_rate",)))
    assert down.value.reason == "contract_broken"


async def test_n2_an_http_client_failure_reaches_the_tool_as_a_plain_refusal(monkeypatch,
                                                                            vendor_bound):
    import httpx

    class Refusing:
        async def get(self, endpoint, params, *, max_bytes):
            raise httpx.ConnectError("vendor.example:443 refused, key=s3cret")

    await _publish_vendor_binding(precedence=0)
    _connect(monkeypatch, Refusing())
    out = await _ask(BRIGHTON, metric=KEY, start=str(DAY), end=str(DAY))
    assert out["unsupported"] == "source_unavailable" and "upstream_failed" in out["detail"]
    assert "s3cret" not in json.dumps(out) and "vendor.example" not in json.dumps(out)


async def test_n2_the_response_size_is_capped_before_it_is_decoded(monkeypatch):
    vendor = FakeVendor([[{**_line(1, "PICKED_SHORT", 10, 8), "note": "x" * 2_000}]])
    _connect(monkeypatch, vendor)
    monkeypatch.setattr(vendor_api, "LIMITS", SourceLimits(
        timeout_seconds=1, max_pages=20, max_rows=100, max_bytes=1_000,
        max_staleness=timedelta(hours=6)))
    with pytest.raises(AdapterUnavailable) as down:
        await _vendor()
    assert down.value.reason == "partial" and vendor.max_bytes == 1_000


async def test_n2_a_site_standing_for_another_warehouse_code_is_served(monkeypatch):
    # site BRI is warehouse BRX for company 911 (a trusted site mapping, chunk 223)
    vendor = FakeVendor([[_line(1, "PICKED_SHORT", 10, 8, company="911", warehouse="BRX")]])

    def connection_for(customer_code, site_id):
        return vendor_api.VendorConnection(client=vendor, account="acct", vendor_site="V-BRI",
                                           warehouses=frozenset({"BRX"}),
                                           filters_by_pair=True)

    monkeypatch.setattr(vendor_api, "connection_for", connection_for)
    result = await source_adapters.run(vendor_api.PICK_LINES, CC, "BRI", (("911", "BRX"),),
                                       START, END, now=END + timedelta(hours=1),
                                       session_factory=async_session)
    assert result.record["pick_lines"] == 1
    with pytest.raises(AdapterUnavailable) as down:      # a warehouse the account does not hold
        await source_adapters.run(vendor_api.PICK_LINES, CC, "BRI", (("911", "LON"),),
                                  START, END, now=END + timedelta(hours=1),
                                  session_factory=async_session)
    assert down.value.reason == "scope_unenforceable"


# ---- Codex's third review of step N, 22 Dec 2026 ----

def _two_warehouses(monkeypatch, vendor):
    def connection_for(customer_code, site_id):
        return vendor_api.VendorConnection(client=vendor, account="acct", vendor_site="V-B",
                                           warehouses=frozenset({"BRX", "BRY"}),
                                           filters_by_pair=True)

    monkeypatch.setattr(vendor_api, "connection_for", connection_for)


async def test_n3_the_vendor_is_asked_for_the_exact_pairs_and_held_to_them(monkeypatch):
    one = FakeVendor([[_line(1, "PICKED_SHORT", 10, 8, site="V-B", warehouse="BRX")]])
    _two_warehouses(monkeypatch, one)
    await source_adapters.run(vendor_api.PICK_LINES, CC, "B", (("701", "BRX"),), START, END,
                              now=END + timedelta(hours=1), session_factory=async_session)
    both = FakeVendor([[_line(1, "PICKED_SHORT", 10, 8, site="V-B", warehouse="BRX")]])
    _two_warehouses(monkeypatch, both)
    await source_adapters.run(vendor_api.PICK_LINES, CC, "B", (("701", "BRX"), ("701", "BRY")),
                              START, END, now=END + timedelta(hours=1),
                              session_factory=async_session)
    assert json.loads(one.asked[0][1]["pairs"]) == [["701", "BRX"]]
    assert json.loads(both.asked[0][1]["pairs"]) == [["701", "BRX"], ["701", "BRY"]]
    # a record of a pair the scope does not hold refuses the read
    wider = FakeVendor([[_line(1, "PICKED_SHORT", 10, 8, site="V-B", warehouse="BRY")]])
    _two_warehouses(monkeypatch, wider)
    with pytest.raises(AdapterUnavailable) as down:
        await source_adapters.run(vendor_api.PICK_LINES, CC, "B", (("701", "BRX"),), START, END,
                                  now=END + timedelta(hours=1), session_factory=async_session)
    assert down.value.reason == "contract_broken"


@pytest.mark.parametrize("places", [
    (("701", "BRI"), ("701", "BRI")),          # the same pair twice
    ((None, "BRI"), ("701", "BRI")),           # every company and one of them
])
async def test_n3_overlapping_scope_entries_count_each_row_once(places):
    query = database.ApprovedQuery(name="test:values", version="q1", sql=VALUES,
                                   to_facts=database.pick_lines_to_fill_rate)
    result = await _gate(database.spec_of(query, outputs=("fill_rate",)), places=places)
    expected = 2 if places[0][0] == "701" else 3
    assert result.record["pick_lines"] == expected


async def test_n3_a_refusal_raised_by_the_transport_keeps_none_of_its_words(monkeypatch):
    class Chatty:
        async def get(self, endpoint, params, *, max_bytes):
            raise AdapterUnavailable("refused", "internal host 10.0.0.9 said token=abc123")

    _connect(monkeypatch, Chatty())
    with pytest.raises(AdapterUnavailable) as down:
        await _vendor()
    assert down.value.reason == "upstream_failed"
    assert "abc123" not in str(down.value) and "10.0.0.9" not in str(down.value)


@pytest.mark.parametrize("huge", ["1e30", "123456789012345678", "0.0000001"])
async def test_n3_quantities_outside_the_supported_range_are_refused(monkeypatch, huge):
    _connect(monkeypatch, FakeVendor([[_line(1, "AWAITING", None, huge)]]))
    with pytest.raises(AdapterUnavailable) as down:
        await _vendor()
    assert down.value.reason == "contract_broken"


# ---- Codex's fourth review of step N, 22 Dec 2026 ----

async def test_n4_a_warehouse_code_with_a_comma_keeps_its_scope(monkeypatch):
    vendor = FakeVendor([[_line(1, "PICKED_SHORT", 10, 8, site="V-N",
                                warehouse="North, Annex")]])

    def connection_for(customer_code, site_id):
        return vendor_api.VendorConnection(client=vendor, account="acct", vendor_site="V-N",
                                           warehouses=frozenset({"North, Annex"}),
                                           filters_by_pair=True)

    monkeypatch.setattr(vendor_api, "connection_for", connection_for)
    result = await source_adapters.run(vendor_api.PICK_LINES, CC, "N",
                                       (("701", "North, Annex"),), START, END,
                                       now=END + timedelta(hours=1),
                                       session_factory=async_session)
    assert result.record["pick_lines"] == 1
    assert json.loads(vendor.asked[0][1]["pairs"]) == [["701", "North, Annex"]]


async def test_n4_numeric_json_quantities_keep_their_precision(monkeypatch):
    class Raw(FakeVendor):
        async def get(self, endpoint, params, *, max_bytes):
            self.asked.append((endpoint, dict(params)))
            item = _line(1, "PICKED_SHORT", 0, 0)
            body = json.dumps({**self.body(0), "items": [item]})
            # numeric JSON values a float cannot hold: a millionth short of a trillion
            return body.replace('"ordered_qty": 0', '"ordered_qty": 999999999999.999999').replace(
                '"picked_qty": 0', '"picked_qty": 999999999999.999998').encode()

    _connect(monkeypatch, Raw([[]]))
    result = await _vendor()
    assert result.record["short_lines"] == 1
    assert result.record["units_short"] == {"unknown": "0.000001"}


async def test_n4_the_same_line_id_in_two_warehouses_is_two_lines(monkeypatch):
    vendor = FakeVendor([[_line(1, "PICKED_SHORT", 10, 8, site="V-B", warehouse="BRX"),
                          _line(1, "PICKED_SHORT", 10, 8, site="V-B", warehouse="BRY")]])
    _two_warehouses(monkeypatch, vendor)
    result = await source_adapters.run(vendor_api.PICK_LINES, CC, "B",
                                       (("701", "BRX"), ("701", "BRY")), START, END,
                                       now=END + timedelta(hours=1),
                                       session_factory=async_session)
    assert result.record["pick_lines"] == 2


# ---- Codex's fifth review of step N, 22 Dec 2026 ----

def test_n5_a_rate_is_one_only_when_nothing_was_short():
    # a line a millionth short of a trillion units: its share is just under 1 (chunk 419)
    share = fill_rate.line_share(Decimal("999999999999.999999"), Decimal("999999999999.999998"))
    fill, in_full = fill_rate.figures(line_share_sum=share, lines=1, short_lines=1)
    assert fill < 1.0 and in_full == 0.0
    nearly_none, _ = fill_rate.figures(
        line_share_sum=fill_rate.line_share(Decimal("999999999999.999999"), Decimal("0.000001")),
        lines=1, short_lines=1)
    assert nearly_none > 0.0
    assert fill_rate.figures(line_share_sum=Decimal(1), lines=1, short_lines=0) == (1.0, 1.0)


async def test_n5_the_ask_reply_never_says_100_percent_after_a_shortage(monkeypatch,
                                                                       vendor_bound):
    from app.agent.runtime.governed import governed_answer

    await _publish_vendor_binding(precedence=0)
    noon = datetime.combine(DAY, datetime.min.time(), UTC) + timedelta(hours=10)

    class Raw(FakeVendor):
        async def get(self, endpoint, params, *, max_bytes):
            self.asked.append((endpoint, dict(params)))
            body = json.dumps({**self.body(0),
                               "items": [_line(1, "PICKED_SHORT", 0, 0, at=noon)]})
            return body.replace('"ordered_qty": 0', '"ordered_qty": 999999999999.999999').replace(
                '"picked_qty": 0', '"picked_qty": 999999999999.999998').encode()

    _connect(monkeypatch, Raw([[]], as_of=_recent()))
    from app.services.analytics_agent import metric_tools

    result = await metric_tools.run_metric_tool(BRIGHTON, {"metric": KEY, "start": str(DAY),
                                                           "end": str(DAY)})
    answer, _ = governed_answer("", [{"tool": "get_metric", "args": {}, "result": result}])
    assert ">99.9%" in answer and "100%" not in answer


async def test_n5_a_repeat_with_another_completion_time_refuses(monkeypatch):
    first = _line(1, "PICKED_SHORT", 10, 8, at=START + timedelta(hours=8))
    again = _line(1, "PICKED_SHORT", 10, 8, at=START + timedelta(hours=9))
    _connect(monkeypatch, FakeVendor([[first], [again]]))
    with pytest.raises(AdapterUnavailable) as down:
        await _vendor()
    assert down.value.reason == "contract_broken"


# ---- Codex's sixth review of step N, 22 Dec 2026 ----

def test_n6_zero_percent_is_only_shown_for_exactly_nothing():
    from app.agent.runtime.governed import _value

    assert _value(0.0001, "share") == "<0.1%" and _value(0.0, "share") == "0%"


def test_n6_the_contract_holds_the_endpoints_exactly():
    # a short line is in GOOD, so 100% is wrong however tiny the shortage, and so is 0%
    # while a line was picked in full (chunk 419: the rate follows the lines' shares)
    one_short = {**GOOD, "fill_rate": 1.0}
    assert FILL_RATE_CONTRACT.consistency(one_short) is not None
    one_picked = {**GOOD, "fill_rate": 0.0}
    assert FILL_RATE_CONTRACT.consistency(one_picked) is not None
