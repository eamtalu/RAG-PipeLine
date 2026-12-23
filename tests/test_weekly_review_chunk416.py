"""Chunk 416 (Gate 2 step J, part 2): the weekly review's workers, Review and the C6 validator.

The weekly review starts from saved metric ids (plan C10), not from a question: the Stock worker
reads each saved metric through the governed reader (the executor's scope check, then the
governed metrics tool), and every fact it returns names its definition, version, source, mapping
and freshness (C6). Deliveries and Handhelds have no published definition yet (owner, parked
22 Dec 2026), so they say "not defined yet" and read nothing. Review may only relate facts by
their ids; the C6 validator drops a relation whose windows do not overlap and downgrades a cause
without mechanism evidence; the brief is written by code from validated facts, so no sentence
states a figure a fact does not hold.
"""

import asyncio
import json

import pytest

from app.agent.orchestration.handoff import Handoff, Missing
from app.agent.orchestration.orchestrator import Orchestrator
from app.agent.orchestration.workflow import check_plan
from app.agent.orchestration.workflow_state import InMemoryWorkflowStore
from app.agent.workflows.weekly_review import (
    AGENTS,
    WEEKLY_REVIEW,
    Brief,
    Fact,
    Relation,
    StepResult,
    Week,
    WeeklyReviewRunner,
    evidence,
    workers,
)
from app.services.analytics_agent.weekly_review_reader import ScopedMetricReader
from app.services.scoped_data import DataScope
from tests import test_metric_tool_chunk413 as chunk413
from tests.test_metric_tool_chunk413 import CC, DAY, KEY

served = chunk413.served  # fill rate published and mapped to the WMS builder for CC
BRIGHTON = DataScope(CC, site_ids=("BRI",), selected_site="BRI")
WEEK = Week(customer_code=CC, site="BRI", start=str(DAY), end=str(DAY), stock_metrics=(KEY,))


@pytest.fixture(autouse=True)
def _stock_reads_only(monkeypatch):
    """These tests count the Stock reads of their fake readers; the Deliveries section (chunk
    422) reads its two metrics through the same reader, so here it reads none."""
    from app.agent.workflows.weekly_review import workers

    monkeypatch.setattr(workers, "DELIVERY_METRICS", ())


def _fact(fid, start, end, *, kind="figure", value=1, metric="m") -> Fact:
    return Fact(id=fid, kind=kind, metric=metric, metric_version=1, site="BRI", start=start,
                end=end, value=value, unit="lines", evidence_id=f"e-{fid}", source="wms",
                mapping_version=1, adapter=None, adapter_version=None, fresh_at=None,
                read_at=None)


class SpyReader:
    """A governed reader that records every read and answers from a table."""

    def __init__(self, answers=None):
        self.reads, self.answers = [], answers or {}

    async def read(self, week, metric):
        self.reads.append(metric)
        return self.answers[metric]


# ---- the declarations ----

def test_the_weekly_review_plan_checks_against_its_declared_agents():
    check_plan(WEEKLY_REVIEW, AGENTS)
    assert [[s.key for s in stage] for stage in WEEKLY_REVIEW.stages] == [
        ["stock", "deliveries", "handhelds"], ["review"]]
    assert not any(spec.can_write for spec in AGENTS.values())


def test_the_records_round_trip():
    fact = _fact("f1", "2026-09-18T00:00:00+01:00", "2026-09-19T00:00:00+01:00")
    section = StepResult(worker="stock", status="ok", reason="", facts=(fact,))
    assert StepResult.from_record(section.to_record()) == section
    assert Week.from_record(WEEK.to_record()) == WEEK


# ---- the Stock worker on the governed path ----

async def test_stock_reads_its_saved_metrics_and_every_fact_names_its_definition(served):
    section = await workers.stock_section(WEEK, ScopedMetricReader(BRIGHTON))
    assert section.status == "ok" and len(section.facts) == 1
    fact = section.facts[0]
    assert (fact.metric, fact.metric_version, fact.site) == (KEY, 1, "BRI")
    assert fact.value == pytest.approx(0.9) and fact.unit == "share"
    assert (fact.source, fact.mapping_version) == ("wms_413", 1)
    assert fact.evidence_id.startswith(f"{KEY}@v1:BRI:")


async def test_stock_says_which_metric_is_not_defined_and_which_failed():
    reader = SpyReader({
        "fill_rate": {"error": "metric not available: no_published_metric",
                      "unsupported": "no_published_metric", "detail": ""},
        # a broken contract is not worth a retry (a timeout is: see test_r1_a_timeout...)
        "short_lines": {"error": "metric not available: source_unavailable",
                        "unsupported": "source_unavailable", "detail": "contract_broken"}})
    week = Week(customer_code=CC, site="BRI", start=str(DAY), end=str(DAY),
                stock_metrics=("fill_rate", "short_lines"))
    section = await workers.stock_section(week, reader)
    # nothing could be checked for short lines: failed, never an empty "nothing happened"
    assert section.status == "failed" and section.facts == ()
    assert "fill_rate is not defined yet" in section.reason
    assert "short_lines could not be read" in section.reason


async def test_stock_reads_through_the_executors_scope_check(served):
    all_sites = DataScope(CC, site_ids=("BRI", "LON"), selected_site="BRI")
    section = await workers.stock_section(WEEK, ScopedMetricReader(all_sites))
    assert section.status == "failed" and section.facts == ()


@pytest.mark.parametrize("worker", ["handhelds"])
async def test_parked_sections_are_not_defined_and_read_nothing(worker):
    reader = SpyReader()
    section = await workers.undefined_section(worker, WEEK, reader)
    assert section.status == "not_defined" and section.facts == ()
    assert "not defined yet" in section.reason and reader.reads == []


# ---- the C6 validator ----

def test_a_fact_that_differs_from_its_evidence_is_rejected():
    result = {"definition": {"key": "m", "version": 1}, "metric": {"unit": "lines"},
              "site": "BRI", "window": {"from": "2026-09-18", "to": "2026-09-18",
                                        "timezone": "Europe/London"},
              "value": 1, "provenance": {"source": "wms", "mapping_version": 1}}
    fact = evidence.fact_of("stock", 1, result)
    assert evidence.fact_problem(fact, result) is None
    assert evidence.fact_problem(fact.__class__(**{**fact.__dict__, "value": 2}), result)
    assert evidence.fact_problem(fact.__class__(**{**fact.__dict__, "site": "LON"}), result)
    assert evidence.fact_problem(fact.__class__(**{**fact.__dict__, "evidence_id": "e9"}),
                                 result)


def test_relations_need_proven_overlap_and_a_cause_needs_its_mechanism():
    h07 = _fact("f1", "2026-12-17T14:00:00+00:00", "2026-12-17T16:00:00+00:00",
                kind="observation")
    route = _fact("f2", "2026-12-17T14:10:00+00:00", "2026-12-17T16:10:00+00:00",
                  kind="observation")
    scans = _fact("f3", "2026-12-17T14:02:00+00:00", "2026-12-17T16:01:00+00:00",
                  kind="observation")
    later = _fact("f4", "2026-12-17T17:00:00+00:00", "2026-12-17T18:00:00+00:00",
                  kind="observation")
    facts = {f.id: f for f in (h07, route, scans, later)}
    proposed = [
        Relation(kind="correlation", fact_ids=("f1", "f2"),
                 overlap_start="2026-12-17T14:10:00+00:00",
                 overlap_end="2026-12-17T16:00:00+00:00"),
        Relation(kind="cause", fact_ids=("f1", "f2"),
                 overlap_start="2026-12-17T14:10:00+00:00",
                 overlap_end="2026-12-17T16:00:00+00:00"),                  # no mechanism
        Relation(kind="correlation", fact_ids=("f1", "f4"),
                 overlap_start="2026-12-17T16:00:00+00:00",
                 overlap_end="2026-12-17T17:00:00+00:00"),                  # no overlap
        Relation(kind="correlation", fact_ids=("f1", "f2"),
                 overlap_start="2026-12-17T13:00:00+00:00",
                 overlap_end="2026-12-17T16:00:00+00:00"),                  # wrong overlap
        Relation(kind="cause", fact_ids=("f1", "f2"),
                 overlap_start="2026-12-17T14:10:00+00:00",
                 overlap_end="2026-12-17T16:00:00+00:00",
                 mechanism_evidence_ids=("f3",)),
        Relation(kind="correlation", fact_ids=("f1", "f9"),
                 overlap_start="2026-12-17T14:10:00+00:00",
                 overlap_end="2026-12-17T16:00:00+00:00"),                  # unknown fact
    ]
    kept, notes = evidence.checked_relations(proposed, facts)
    # no cause stands yet (review of step J part 2): both causes become the one correlation
    assert [(r.kind, r.fact_ids) for r in kept] == [("correlation", ("f1", "f2"))]
    assert sum("downgraded" in note for note in notes) == 2
    assert any("do not overlap" in note for note in notes)
    assert any("unknown" in note for note in notes)


# ---- Review and the brief ----

async def test_review_writes_the_brief_from_validated_facts_and_names_what_is_missing():
    fact = _fact("stock-1", "2026-09-18T00:00:00+01:00", "2026-09-19T00:00:00+01:00",
                 value=0.9, metric="fill_rate")
    fact = fact.__class__(**{**fact.__dict__, "unit": "share"})
    stock = StepResult(worker="stock", status="ok", reason="", facts=(fact,))
    deliveries = StepResult(worker="deliveries", status="not_defined",
                            reason="not defined yet: delivery performance is parked", facts=())
    handoff = Handoff(StepResult, (stock, deliveries), ("stock", "deliveries"),
                      (Missing("handhelds", "timeout"),))

    class Claims:
        async def propose(self, sections):
            # a proposal that also tries to state a figure of its own
            return [{"kind": "correlation", "fact_ids": ["stock-1", "ghost"],
                     "overlap_start": "x", "overlap_end": "y", "text": "fill rate was 99%"}]

    brief = await workers.review(handoff, Claims())
    assert "fill_rate at BRI, 2026-09-18 to 2026-09-18: 90%" in brief.text
    assert "Deliveries: not defined yet" in brief.text
    assert "Handhelds: not available this week: the source did not answer in time" in brief.text
    assert "99%" not in brief.text and brief.relations == ()


# ---- the whole workflow through the orchestrator ----

async def test_the_weekly_review_runs_end_to_end_with_one_worker_down(served):
    class Readers:
        def __call__(self, week):
            return ScopedMetricReader(BRIGHTON)

    class HandheldsDown(WeeklyReviewRunner):
        async def run(self, agent, given, **kwargs):
            if agent.name == "handhelds":
                raise TimeoutError("the telemetry source did not answer")
            return await super().run(agent, given, **kwargs)

    runner = HandheldsDown(reader_for=Readers(), proposer=workers.NoRelations())

    async def allowed(_run):
        return True

    orchestrator = Orchestrator(AGENTS, runner, InMemoryWorkflowStore(), may_resume=allowed)
    result = await orchestrator.start(WEEKLY_REVIEW, WEEK, customer_code=CC)
    assert result.status == "partial"
    assert [m.step for m in result.missing] == ["handhelds"]
    brief = result.output
    assert isinstance(brief, Brief)
    assert f"{KEY} at BRI" in brief.text and "Handhelds: not available" in brief.text
    assert Brief.from_record(json.loads(json.dumps(brief.to_record()))) == brief


# ---- Codex's review of step J part 2, 22 Dec 2026 ----

def _figure(metric="fill_rate", *, value=0.9, read_at="2026-12-22T07:00:00+00:00",
            complete=True, unsupported=None, detail=""):
    if unsupported:
        return {"error": f"metric not available: {unsupported}", "unsupported": unsupported,
                "detail": detail}
    return {"definition": {"key": metric, "version": 1},
            "metric": {"key": metric, "unit": "share"}, "site": "BRI",
            "window": {"from": str(DAY), "to": str(DAY), "timezone": "Europe/London"},
            "value": value, "is_complete": complete,
            "provenance": {"source": "wms", "mapping_version": 1, "read_at": read_at,
                           "fresh_at": None}}


@pytest.mark.parametrize("scope", [
    DataScope(CC, site_ids=("LON",), selected_site="LON"),          # another site
    DataScope("other-tenant", site_ids=("BRI",), selected_site="BRI"),  # another tenant
])
async def test_r1_the_reader_refuses_a_scope_that_is_not_the_runs(served, scope):
    reader = ScopedMetricReader(scope)
    out = await reader.read(WEEK, KEY)
    assert out["unsupported"] == "scope_mismatch" and "value" not in out


def test_r1_figures_over_a_reporting_window_are_never_related_and_no_cause_stands():
    a = _fact("f1", "2026-12-17T14:00:00+00:00", "2026-12-17T16:00:00+00:00",
              kind="observation")
    b = _fact("f2", "2026-12-17T14:10:00+00:00", "2026-12-17T16:10:00+00:00",
              kind="observation")
    fridge = _fact("f3", "2026-12-20T09:00:00+00:00", "2026-12-20T09:05:00+00:00",
                   kind="observation")
    week_a = _fact("w1", "2026-12-15T00:00:00+00:00", "2026-12-22T00:00:00+00:00")
    week_b = _fact("w2", "2026-12-15T00:00:00+00:00", "2026-12-22T00:00:00+00:00")
    facts = {f.id: f for f in (a, b, fridge, week_a, week_b)}
    kept, _notes = evidence.checked_relations([
        Relation(kind="cause", fact_ids=("f1", "f2"),
                 overlap_start="2026-12-17T14:10:00+00:00",
                 overlap_end="2026-12-17T16:00:00+00:00", mechanism_evidence_ids=("f3",)),
        Relation(kind="correlation", fact_ids=("w1", "w2"),
                 overlap_start="2026-12-15T00:00:00+00:00",
                 overlap_end="2026-12-22T00:00:00+00:00"),
    ], facts)
    assert [(r.kind, r.fact_ids) for r in kept] == [("correlation", ("f1", "f2"))]


async def test_r1_a_timeout_is_retried_and_leaves_the_run_partial():
    class SlowReader:
        reads = 0

        async def read(self, week, metric):
            SlowReader.reads += 1
            return _figure(unsupported="source_unavailable", detail="timed_out: wms slow")

    runner = WeeklyReviewRunner(reader_for=lambda week: SlowReader(),
                                proposer=workers.NoRelations())

    async def allowed(_run):
        return True

    week = Week(customer_code=CC, site="BRI", start=str(DAY), end=str(DAY),
                stock_metrics=("fill_rate",))
    result = await Orchestrator(AGENTS, runner, InMemoryWorkflowStore(),
                                may_resume=allowed).start(WEEKLY_REVIEW, week, customer_code=CC)
    # the worker tries the read once more (C5); still down, the section is failed and named
    assert SlowReader.reads == 2 and result.status == "partial"
    assert result.outcomes["stock"].output.status == "failed"


@pytest.mark.parametrize("answer, status, words", [
    (_figure(unsupported="no_published_metric"), "not_defined", "is not defined yet"),
    (_figure(unsupported="no_coverage"), "failed", "has no source for this period"),
    (_figure(value=None, complete=False), "failed", "incomplete"),
    (_figure(value=None), "empty", ""),
])
async def test_r1_stock_tells_undefined_uncovered_incomplete_and_empty_apart(answer, status,
                                                                            words):
    week = Week(customer_code=CC, site="BRI", start=str(DAY), end=str(DAY),
                stock_metrics=("fill_rate",))
    section = await workers.stock_section(week, SpyReader({"fill_rate": answer}))
    assert section.status == status and words in section.reason


async def test_r1_a_fact_is_the_saved_metric_and_names_its_exact_read():
    week = Week(customer_code=CC, site="BRI", start=str(DAY), end=str(DAY),
                stock_metrics=("fill_rate",))
    wrong = await workers.stock_section(week, SpyReader({"fill_rate": _figure("short_lines")}))
    assert wrong.status == "failed" and wrong.facts == ()
    first = await workers.stock_section(week, SpyReader({"fill_rate": _figure()}))
    again = await workers.stock_section(week, SpyReader(
        {"fill_rate": _figure(value=0.8, read_at="2026-12-22T08:00:00+00:00")}))
    assert first.facts[0].evidence_id != again.facts[0].evidence_id
    fact, result = first.facts[0], _figure()
    altered = fact.__class__(**{**fact.__dict__, "fresh_at": "2026-12-22T09:00:00+00:00"})
    assert evidence.fact_problem(altered, result)


async def test_r1_a_failing_proposer_keeps_the_brief():
    fact = _fact("stock-1", "2026-09-18T00:00:00+01:00", "2026-09-19T00:00:00+01:00")
    stock = StepResult(worker="stock", status="ok", reason="", facts=(fact,))

    class Broken:
        async def propose(self, sections):
            raise TimeoutError("the model did not answer")

    brief = await workers.review(Handoff(StepResult, (stock,), ("stock",), ()), Broken())
    assert "m at BRI" in brief.text and brief.relations == ()


def test_r1_an_observation_shows_its_own_times():
    outage = _fact("h1", "2026-12-17T14:00:00+00:00", "2026-12-17T16:00:00+00:00",
                   kind="observation")
    line = workers._fact_line(outage)
    assert "2026-12-17 14:00 UTC to 2026-12-17 16:00 UTC" in line and "2026-12-16" not in line


# ---- Codex's second review of step J part 2, 22 Dec 2026 ----

async def test_r2_the_reader_checks_the_week_it_is_asked_for_not_its_own(served):
    other = Week(customer_code="other-tenant", site="BRI", start=str(DAY), end=str(DAY),
                 stock_metrics=(KEY,))
    reader = ScopedMetricReader(BRIGHTON)          # a Brighton scope of tenant CC
    out = await reader.read(other, KEY)
    assert out["unsupported"] == "scope_mismatch"


async def test_r2_a_sibling_timeout_keeps_the_good_figure_and_marks_the_run_partial():
    class Mixed:
        async def read(self, week, metric):
            if metric == "short_lines":
                return _figure(unsupported="source_unavailable", detail="timed_out: slow")
            return _figure()

    week = Week(customer_code=CC, site="BRI", start=str(DAY), end=str(DAY),
                stock_metrics=("fill_rate", "short_lines"))
    section = await workers.stock_section(week, Mixed())
    assert section.status == "ok" and len(section.facts) == 1
    assert "short_lines could not be read" in section.reason

    class Uncovered:
        async def read(self, week, metric):
            return _figure(unsupported="no_coverage")

    async def allowed(_run):
        return True

    runner = WeeklyReviewRunner(reader_for=lambda _w: Uncovered(),
                                proposer=workers.NoRelations())
    result = await Orchestrator(AGENTS, runner, InMemoryWorkflowStore(),
                                may_resume=allowed).start(WEEKLY_REVIEW, week, customer_code=CC)
    assert result.status == "partial"


async def test_r2_no_assessable_line_is_never_a_successful_zero():
    unknown = {**_figure("short_lines", value=0, complete=False),
               "evidence": {"pick_lines": 3, "lines_unknown": 3, "short_lines": 0}}
    week = Week(customer_code=CC, site="BRI", start=str(DAY), end=str(DAY),
                stock_metrics=("short_lines",))
    section = await workers.stock_section(week, SpyReader({"short_lines": unknown}))
    assert section.status == "failed" and "no lines could be assessed" in section.reason


def test_r2_every_read_has_its_own_evidence_and_its_kind_is_checked():
    one = _figure(value=0.9)
    two = _figure(value=0.8)                     # same watermark and read time, other value
    assert evidence.evidence_id_of(one) != evidence.evidence_id_of(two)
    fact = evidence.fact_of("stock", 1, one)
    assert fact.read_at == "2026-12-22T07:00:00+00:00" and fact.fresh_at is None
    relabelled = fact.__class__(**{**fact.__dict__, "kind": "observation"})
    assert evidence.fact_problem(relabelled, one)


def test_r2_one_relation_said_three_ways_is_kept_once():
    a = _fact("f1", "2026-12-17T14:00:00+00:00", "2026-12-17T16:00:00+00:00",
              kind="observation")
    b = _fact("f2", "2026-12-17T14:10:00+00:00", "2026-12-17T16:10:00+00:00",
              kind="observation")
    facts = {"f1": a, "f2": b}
    said = [Relation(kind="correlation", fact_ids=ids, overlap_start=s, overlap_end=e)
            for ids, s, e in ((("f1", "f2"), "2026-12-17T14:10:00+00:00",
                               "2026-12-17T16:00:00+00:00"),
                              (("f2", "f1"), "2026-12-17T14:10:00Z", "2026-12-17T16:00:00Z"),
                              (("f1", "f2"), "2026-12-17T15:10:00+01:00",
                               "2026-12-17T17:00:00+01:00"))]
    kept, _notes = evidence.checked_relations(said, facts)
    assert len(kept) == 1


def test_r2_observation_times_survive_a_clock_change():
    # 26 Oct 2025, 01:30 BST to 01:15 GMT is a 45-minute outage across the change
    outage = _fact("h1", "2025-10-26T01:30:00+01:00", "2025-10-26T01:15:00+00:00",
                   kind="observation")
    assert "2025-10-26 00:30 UTC to 2025-10-26 01:15 UTC" in workers._fact_line(outage)


# ---- Codex's third review of step J part 2, 22 Dec 2026 ----

@pytest.mark.parametrize("second_try, status, run_status", [
    ("timeout", "ok", "partial"),          # still down: 90% kept, failure named, run partial
    ("served", "ok", "done"),              # the retry worked: both figures, run done
])
async def test_r3_a_mixed_stock_failure_retries_the_failed_read_once(second_try, status,
                                                                    run_status):
    calls = {"short_lines": 0}

    class Mixed:
        async def read(self, week, metric):
            if metric == "short_lines":
                calls["short_lines"] += 1
                if calls["short_lines"] == 1 or second_try == "timeout":
                    return _figure(unsupported="source_unavailable", detail="timed_out: slow")
                return _figure("short_lines", value=1)
            return _figure()

    week = Week(customer_code=CC, site="BRI", start=str(DAY), end=str(DAY),
                stock_metrics=("fill_rate", "short_lines"))
    runner = WeeklyReviewRunner(reader_for=lambda _w: Mixed(), proposer=workers.NoRelations())

    async def allowed(_run):
        return True

    result = await Orchestrator(AGENTS, runner, InMemoryWorkflowStore(),
                                may_resume=allowed).start(WEEKLY_REVIEW, week, customer_code=CC)
    stock = result.outcomes["stock"].output
    assert calls["short_lines"] == 2
    assert stock.status == status and stock.facts[0].value == pytest.approx(0.9)
    assert result.status == run_status
    if second_try == "timeout":
        assert "short_lines could not be read" in stock.reason and len(stock.facts) == 1


def test_r3_a_fact_names_the_adapter_and_version_that_read_it():
    result = _figure()
    result["provenance"].update(adapter="report_builder:fill_rate", adapter_version="fill_rate.1")
    fact = evidence.fact_of("stock", 1, result)
    assert (fact.adapter, fact.adapter_version) == ("report_builder:fill_rate", "fill_rate.1")
    assert Fact.from_record(json.loads(json.dumps(fact.to_record()))) == fact
    other = fact.__class__(**{**fact.__dict__, "adapter_version": "fill_rate.2"})
    assert evidence.fact_problem(other, result)


# ---- Codex's fourth review of step J part 2, 22 Dec 2026 ----

async def test_r4_a_last_attempt_reads_each_metric_once_and_names_the_failures():
    reads = []

    class TwoDown:
        async def read(self, week, metric):
            reads.append(metric)
            if metric in ("short_lines", "units_short"):
                return _figure(unsupported="source_unavailable", detail="timed_out: slow")
            return _figure()

    week = Week(customer_code=CC, site="BRI", start=str(DAY), end=str(DAY),
                stock_metrics=("fill_rate", "short_lines", "units_short"))
    section = await workers.stock_section(week, TwoDown(), is_last_attempt=True)
    assert reads == ["fill_rate", "short_lines", "units_short"]
    assert section.status == "ok" and section.has_failures


@pytest.mark.parametrize("detail, words", [
    ("timed_out: wms slow", "the source did not respond in time"),
    ("upstream_failed: ConnectionError", "the source could not be reached"),
    ("contract_broken: bad field", "the source sent data that failed its checks"),
])
async def test_r4_the_brief_says_why_a_read_failed_without_raw_detail(detail, words):
    week = Week(customer_code=CC, site="BRI", start=str(DAY), end=str(DAY),
                stock_metrics=("fill_rate",))
    answer = _figure(unsupported="source_unavailable", detail=detail)
    section = await workers.stock_section(week, SpyReader({"fill_rate": answer}))
    brief = await workers.review(Handoff(StepResult, (section,), ("stock",), ()),
                                 workers.NoRelations())
    assert f"Stock: not available this week: fill_rate could not be read: {words}" in brief.text
    assert "wms slow" not in brief.text and "bad field" not in brief.text


# ---- Codex's fifth review of step J part 2, 22 Dec 2026 ----

def _sequence_reader(reads, down=("short_lines", "units_short"), dies_on=None):
    class Reader:
        async def read(self, week, metric):
            reads.append(metric)
            if dies_on is not None and len(reads) == dies_on:
                raise asyncio.CancelledError()          # the process stops mid-read
            if metric in down:
                return _figure(unsupported="source_unavailable", detail="timed_out: slow")
            return _figure()

    return Reader()


WEEK3 = Week(customer_code=CC, site="BRI", start=str(DAY), end=str(DAY),
             stock_metrics=("fill_rate", "short_lines", "units_short"))


async def _allowed(_run):
    return True


async def test_r5_the_step_retry_is_the_orchestrators_stored_one():
    reads = []
    runner = WeeklyReviewRunner(reader_for=lambda _w: _sequence_reader(reads),
                                proposer=workers.NoRelations())
    result = await Orchestrator(AGENTS, runner, InMemoryWorkflowStore(),
                                may_resume=_allowed).start(WEEKLY_REVIEW, WEEK3, customer_code=CC)
    # one retry of the step, counted and stored by the orchestrator, re-reading only the first
    # failed read (seventh review: one read retried per step, C5, C7)
    assert reads == ["fill_rate", "short_lines", "units_short", "short_lines"]
    assert result.outcomes["stock"].attempts == 2 and result.status == "partial"
    assert result.outcomes["stock"].output.facts[0].value == pytest.approx(0.9)


# (a crash during the retry: test_r7_a_crash_during_the_last_attempt_keeps_the_saved_figures)


# ---- Codex's sixth review of step J part 2, 22 Dec 2026 ----

async def test_r6_a_retry_rereads_only_the_failed_read_and_keeps_the_figure():
    reads = []

    class Flaky:
        async def read(self, week, metric):
            reads.append(metric)
            first_pass = len(reads) <= 2
            if metric == "short_lines" and first_pass:
                return _figure(unsupported="source_unavailable", detail="timed_out: slow")
            if metric == "fill_rate" and not first_pass:
                # would time out if it were read again: the retry must not read it
                return _figure(unsupported="source_unavailable", detail="timed_out: slow")
            return _figure(metric, value=0.9 if metric == "fill_rate" else 1)

    week = Week(customer_code=CC, site="BRI", start=str(DAY), end=str(DAY),
                stock_metrics=("fill_rate", "short_lines"))
    runner = WeeklyReviewRunner(reader_for=lambda _w: Flaky(), proposer=workers.NoRelations())
    result = await Orchestrator(AGENTS, runner, InMemoryWorkflowStore(),
                                may_resume=_allowed).start(WEEKLY_REVIEW, week, customer_code=CC)
    stock = result.outcomes["stock"].output
    assert reads == ["fill_rate", "short_lines", "short_lines"]
    assert [(f.metric, f.value) for f in stock.facts] == [("fill_rate", 0.9),
                                                          ("short_lines", 1)]
    assert [f.id for f in stock.facts] == ["stock-1", "stock-2"]
    assert result.status == "done" and not stock.has_failures


# ---- Codex's seventh review of step J part 2, 22 Dec 2026 ----

async def test_r7_a_crash_during_the_last_attempt_keeps_the_saved_figures():
    from datetime import datetime, timedelta, timezone

    reads, store = [], InMemoryWorkflowStore()
    start = datetime(2026, 12, 28, 7, 0, tzinfo=timezone.utc)
    # attempt 1: fill 90%, short and units time out; attempt 2 dies retrying short lines
    runner = WeeklyReviewRunner(reader_for=lambda _w: _sequence_reader(reads, dies_on=4),
                                proposer=workers.NoRelations())
    with pytest.raises(asyncio.CancelledError):
        await Orchestrator(AGENTS, runner, store, may_resume=_allowed,
                           clock=lambda: start).start(WEEKLY_REVIEW, WEEK3, customer_code=CC,
                                                      run_id="run-r7")
    resumed = await Orchestrator(AGENTS, runner, store, may_resume=_allowed,
                                 clock=lambda: start + timedelta(hours=1)).resume(
        WEEKLY_REVIEW, customer_code=CC, run_id="run-r7")
    assert len(reads) == 4                       # no new source call on resume
    stock = resumed.outcomes["stock"].output
    assert stock.facts[0].value == pytest.approx(0.9) and stock.has_failures
    assert "short_lines could not be read" in stock.reason
    assert "units_short could not be read" in stock.reason
    assert resumed.status == "partial" and "0.9" not in resumed.output.text
    assert "90%" in resumed.output.text


# ---- Codex's eighth review of step J part 2, 22 Dec 2026 ----

def test_r8_a_week_cannot_name_a_metric_twice():
    with pytest.raises(ValueError):
        Week(customer_code=CC, site="BRI", start=str(DAY), end=str(DAY),
             stock_metrics=("fill_rate", "fill_rate"))
    with pytest.raises(ValueError):
        Week.from_record({**WEEK.to_record(), "stock_metrics": ["fill_rate", "fill_rate"]})


async def test_r8_a_finalizer_error_is_a_step_failure_and_review_still_runs():
    reads = []

    class Breaks(WeeklyReviewRunner):
        async def finalize(self, agent, given, *, progress, failure):
            raise ValueError("the checkpoint could not be read")

    # attempt 1: short lines times out (progress saved); attempt 2 raises an ordinary error
    class Reader:
        async def read(self, week, metric):
            reads.append(metric)
            if len(reads) == 4:
                raise RuntimeError("the reader broke")
            if metric == "short_lines":
                return _figure(unsupported="source_unavailable", detail="timed_out: slow")
            return _figure(metric)

    runner = Breaks(reader_for=lambda _w: Reader(), proposer=workers.NoRelations())
    result = await Orchestrator(AGENTS, runner, InMemoryWorkflowStore(),
                                may_resume=_allowed).start(WEEKLY_REVIEW, WEEK3, customer_code=CC)
    assert result.status == "partial" and [m.step for m in result.missing] == ["stock"]
    assert "Stock: not available this week" in result.output.text


async def test_r8_a_finalized_section_gives_the_real_reason():
    progress = workers.StockProgress(facts=(), notes={}, pending=("short_lines",))
    timed_out = workers.stock_from_progress(progress, failure="timeout")
    assert "short_lines could not be read: the source did not respond in time" in timed_out.reason
    stopped = workers.stock_from_progress(progress, failure="interrupted")
    assert "short_lines could not be read: the step was interrupted" in stopped.reason


# ---- Codex's ninth review of step J part 2, 22 Dec 2026 ----

async def test_r9_a_metadata_timeout_is_a_per_metric_refusal_so_progress_is_kept(monkeypatch):
    from sqlalchemy.exc import TimeoutError as PoolTimeout

    from app.services.analytics_agent import metric_tools

    calls = []

    async def run(tool, scope, args):
        metric = args["metric"]
        calls.append(metric)
        if metric == "short_lines" and calls.count("short_lines") == 1:
            raise PoolTimeout("the metadata pool timed out")
        if metric == "fill_rate" and calls.count("fill_rate") > 1:
            raise AssertionError("fill rate was read again")
        return json.dumps(_figure(metric, value=0.9 if metric == "fill_rate" else 1))

    monkeypatch.setattr(metric_tools, "run", run)
    week = Week(customer_code=CC, site="BRI", start=str(DAY), end=str(DAY),
                stock_metrics=("fill_rate", "short_lines"))
    runner = WeeklyReviewRunner(reader_for=lambda _w: ScopedMetricReader(BRIGHTON),
                                proposer=workers.NoRelations())
    result = await Orchestrator(AGENTS, runner, InMemoryWorkflowStore(),
                                may_resume=_allowed).start(WEEKLY_REVIEW, week, customer_code=CC)
    assert calls == ["fill_rate", "short_lines", "short_lines"]
    assert [f.metric for f in result.outcomes["stock"].output.facts] == ["fill_rate",
                                                                        "short_lines"]
    assert result.status == "done"


async def test_r9_unexpected_errors_and_cancellation_still_escape_the_reader(monkeypatch):
    from app.services.analytics_agent import metric_tools

    for error in (KeyError("a bug"), asyncio.CancelledError()):
        async def run(tool, scope, args, error=error):
            raise error

        monkeypatch.setattr(metric_tools, "run", run)
        with pytest.raises(type(error)):
            await ScopedMetricReader(BRIGHTON).read(WEEK, KEY)


# ---- Codex's tenth review of step J part 2, 22 Dec 2026 ----

def _driver_error(sqlstate: str):
    from sqlalchemy.exc import DBAPIError

    class DriverError(Exception):
        pass

    orig = DriverError("canceling statement due to statement timeout")
    orig.sqlstate = orig.pgcode = sqlstate
    return DBAPIError("SELECT 1", {}, orig)


async def test_r10_a_statement_timeout_is_a_per_metric_timeout(monkeypatch):
    from app.services.analytics_agent import metric_tools

    async def run(tool, scope, args):
        raise _driver_error("57014")

    monkeypatch.setattr(metric_tools, "run", run)
    out = await ScopedMetricReader(BRIGHTON).read(WEEK, KEY)
    assert out["unsupported"] == "source_unavailable" and out["detail"].startswith("timed_out")


async def test_r10_an_unrelated_database_error_still_escapes(monkeypatch):
    from sqlalchemy.exc import DBAPIError

    from app.services.analytics_agent import metric_tools

    async def run(tool, scope, args):
        raise _driver_error("23505")                     # a unique violation is a bug

    monkeypatch.setattr(metric_tools, "run", run)
    with pytest.raises(DBAPIError):
        await ScopedMetricReader(BRIGHTON).read(WEEK, KEY)


# ---- Codex's eleventh review of step J part 2, 22 Dec 2026 ----

@pytest.mark.parametrize("lost", [
    lambda: ConnectionRefusedError("connection refused"),
    lambda: _driver_error("08006"),                      # the driver's wrapped disconnect
    lambda: __import__("socket").gaierror(-3, "Temporary failure in name resolution"),
    lambda: OSError(__import__("errno").ENETUNREACH, "Network is unreachable"),
    lambda: OSError(__import__("errno").EHOSTUNREACH, "No route to host"),
])
async def test_r11_a_lost_metadata_connection_retries_only_that_read(monkeypatch, lost):
    from app.services.analytics_agent import metric_tools

    calls = []

    async def run(tool, scope, args):
        metric = args["metric"]
        calls.append(metric)
        if metric == "short_lines" and calls.count("short_lines") == 1:
            raise lost()
        if metric == "fill_rate" and calls.count("fill_rate") > 1:
            raise AssertionError("fill rate was read again")
        return json.dumps(_figure(metric, value=0.9 if metric == "fill_rate" else 1))

    monkeypatch.setattr(metric_tools, "run", run)
    week = Week(customer_code=CC, site="BRI", start=str(DAY), end=str(DAY),
                stock_metrics=("fill_rate", "short_lines"))
    runner = WeeklyReviewRunner(reader_for=lambda _w: ScopedMetricReader(BRIGHTON),
                                proposer=workers.NoRelations())
    result = await Orchestrator(AGENTS, runner, InMemoryWorkflowStore(),
                                may_resume=_allowed).start(WEEKLY_REVIEW, week, customer_code=CC)
    assert calls == ["fill_rate", "short_lines", "short_lines"] and result.status == "done"


# ---- Codex's thirteenth review of step J part 2, 22 Dec 2026 ----

async def test_r13_an_unrelated_os_error_still_escapes(monkeypatch):
    import errno

    from app.services.analytics_agent import metric_tools

    async def run(tool, scope, args):
        raise OSError(errno.ENOENT, "No such file or directory")

    monkeypatch.setattr(metric_tools, "run", run)
    with pytest.raises(OSError):
        await ScopedMetricReader(BRIGHTON).read(WEEK, KEY)
