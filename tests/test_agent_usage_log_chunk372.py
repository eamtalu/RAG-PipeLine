"""The usage log (chunk 372): one record per run, per person, with no question or answer text.

`usage_daily` sums cost per tenant, day, provider and model; nothing said who asked, how a run
ended or what one request cost. Now the gateway hands one `UsageEvent` per run to the `UsageLog`
port: the request id (one per message, also when an attempt is repeated), the run id, who and
where, the task and tier, how it ended, and its model calls by provider, model and purpose.
The record never holds the question, the answer or a tool result.
"""

import dataclasses
import logging
from datetime import datetime, timedelta, timezone

import pytest
from langchain_core.messages import AIMessage
from sqlalchemy import delete, select

from app.agent.contracts import ModelPrice
from app.agent.gateway import run_request, snapshot_settings
from app.config.database import async_session
from app.persistence.models.agent_usage_event import AgentUsageEvent
from app.persistence.models.customer import Customer
from app.services.agent_usage.events import PostgresUsageLog
from app.services.logspace_cleanup import purge_logspace
from tests.agent_helpers import analytics_runtime, request_for
from tests.test_agent_model_router_chunk167 import PRIMARY, FailingModel, _factory
from tests.test_agent_usage_accounting_chunk169 import _with_usage
from tests.test_analytics_agent_chunk124 import (  # noqa: F401 - autouse fixture
    CC,
    ScriptedModel,
    clean,
)

PRICES = {PRIMARY: ModelPrice(input_per_million=1.0, output_per_million=4.0)}
FORBIDDEN_KEYS = {"question", "answer", "text", "tool_calls", "result"}


class RecordingLog:
    """A usage log that keeps the rows it was handed."""

    def __init__(self):
        self.rows: list[dict] = []

    async def record(self, row):
        self.rows.append(dict(row))


class BrokenLog:
    async def record(self, row):
        raise RuntimeError("the usage table is away")


class Refusing:
    """An admission that refuses every run for the tenant's hourly limit."""

    async def admit(self, **_):
        return "tenant_per_hour"

    async def release(self, **_):
        return None


def _run_settings():
    rs = snapshot_settings()
    return dataclasses.replace(rs, model=dataclasses.replace(rs.model, name=PRIMARY), prices=PRICES)


def _answering():
    return ScriptedModel(script=[_with_usage("in_scope", inp=100, out=2),
                                 _with_usage("Fine.", inp=900, out=100)], seen=[])


async def _wipe(cc: str = CC):
    async with async_session() as db:
        await db.execute(delete(AgentUsageEvent).where(AgentUsageEvent.customer_code == cc))
        await db.commit()


async def _stored(cc: str = CC) -> list[AgentUsageEvent]:
    async with async_session() as db:
        return list((await db.execute(
            select(AgentUsageEvent).where(AgentUsageEvent.customer_code == cc)
            .order_by(AgentUsageEvent.started_at))).scalars())


# ============================================================ 1. what a run records


async def test_an_answered_run_records_who_what_and_its_model_calls(monkeypatch):
    _factory(monkeypatch, {PRIMARY: _answering()})
    log = RecordingLog()
    request = request_for(CC, "how many shorts today?", site_id="BRI",
                          access={"role": "supervisor", "all_sites": False, "site_ids": ["BRI"]})
    result = await run_request(request, runtime=analytics_runtime(CC),
                               run_settings=_run_settings(), usage_log=log)
    (row,) = log.rows
    assert row["request_id"] == request.request_id and row["run_id"] == result.trace_id
    assert (row["tenant"], row["user_id"], row["role_code"], row["site_id"]) == (
        CC, "test-user", "supervisor", "BRI")
    assert (row["task"], row["agent"], row["tier"], row["outcome"]) == (
        "ask.answer", "analytics", None, "answered")
    assert row["parent_run_id"] is None and row["latency_ms"] >= 0
    assert row["model_calls"] == [{
        "provider": "ollama", "model": PRIMARY, "purpose": "ask.answer", "calls": 2,
        "failed_calls": 0, "input_tokens": 1000, "output_tokens": 102, "cached_tokens": 0,
        "cache_write_tokens": 0,
        "cost_usd": pytest.approx(0.001408)}]
    assert (row["input_tokens"], row["output_tokens"]) == (1000, 102)
    assert row["cost_usd"] == pytest.approx(0.001408)


async def test_a_usage_record_never_holds_the_question_or_the_answer(monkeypatch):
    _factory(monkeypatch, {PRIMARY: _answering()})
    log = RecordingLog()
    await run_request(request_for(CC, "a very private question"),
                      runtime=analytics_runtime(CC), run_settings=_run_settings(), usage_log=log)
    (row,) = log.rows
    assert not FORBIDDEN_KEYS & set(row)
    assert "private" not in repr(row) and "Fine." not in repr(row)


async def test_a_run_refused_by_a_quota_is_one_request_with_no_model_call():
    log = RecordingLog()
    result = await run_request(request_for(CC, "hi"), runtime=analytics_runtime(CC),
                               run_settings=_run_settings(), admission=Refusing(), usage_log=log)
    (row,) = log.rows
    assert result.stop_reason == "declined"
    assert (row["outcome"], row["model_calls"], row["cost_usd"]) == ("declined", [], 0.0)


async def test_a_run_that_raised_is_recorded_as_failed_with_the_calls_it_made(monkeypatch):
    _factory(monkeypatch, {PRIMARY: FailingModel(script=[], seen=[], fail_at=1)})
    log = RecordingLog()
    with pytest.raises(RuntimeError):
        await run_request(request_for(CC, "hi"), runtime=analytics_runtime(CC),
                          run_settings=_run_settings(), usage_log=log)
    (row,) = log.rows
    assert row["outcome"] == "failed"
    assert [(c["calls"], c["failed_calls"]) for c in row["model_calls"]] == [(1, 1)]


async def test_a_workflow_step_names_its_parent_run_and_its_task_and_tier(monkeypatch):
    _factory(monkeypatch, {PRIMARY: _answering()})
    log = RecordingLog()
    await run_request(
        request_for(CC, "hi", parent_run_id="wf-7", task="workflow.worker"),
        runtime=analytics_runtime(CC), run_settings=_run_settings(), usage_log=log)
    (row,) = log.rows
    assert (row["parent_run_id"], row["task"]) == ("wf-7", "workflow.worker")
    assert row["model_calls"][0]["purpose"] == "workflow.worker"


async def test_a_failing_usage_log_leaves_the_answer_unchanged(monkeypatch, caplog):
    _factory(monkeypatch, {PRIMARY: _answering()})
    with caplog.at_level(logging.ERROR):
        result = await run_request(request_for(CC, "hi"), runtime=analytics_runtime(CC),
                                   run_settings=_run_settings(), usage_log=BrokenLog())
    assert result.answer == "Fine."
    assert any("agent.usage_log_failed" in r.getMessage() for r in caplog.records)


# ============================================================ 2. the Postgres log


def _row(run_id: str, *, request_id: str = "req-1", started_at: datetime | None = None) -> dict:
    return {
        "request_id": request_id, "run_id": run_id, "parent_run_id": None, "tenant": CC,
        "user_id": "u-7", "role_code": "supervisor", "site_id": "BRI", "task": "ask.answer",
        "agent": "analytics", "tier": "fast",
        "started_at": started_at or datetime.now(timezone.utc), "latency_ms": 1200,
        "outcome": "answered", "nudges": 1, "escalations": 0, "tool_rounds": 2,
        "model_calls": [{"provider": "bedrock", "model": "bedrock_converse:x",
                         "purpose": "ask.answer", "calls": 3, "failed_calls": 0,
                         "input_tokens": 900, "output_tokens": 100, "cached_tokens": 0,
                         "cost_usd": 0.0013}],
        "input_tokens": 900, "output_tokens": 100, "cost_usd": 0.0013,
    }


async def test_the_postgres_log_stores_a_record_as_handed_over():
    await _wipe()
    await PostgresUsageLog(async_session).record(_row("run-1"))
    (event,) = await _stored()
    assert (event.request_id, event.run_id, event.customer_code, event.user_id) == (
        "req-1", "run-1", CC, "u-7")
    assert (event.role_code, event.site_id, event.tier, event.outcome) == (
        "supervisor", "BRI", "fast", "answered")
    assert (event.nudges, event.escalations, event.tool_rounds, event.latency_ms) == (1, 0, 2, 1200)
    assert event.model_calls[0]["purpose"] == "ask.answer" and float(event.cost_usd) == 0.0013


async def test_two_attempts_of_one_request_are_two_runs_and_one_request():
    await _wipe()
    log = PostgresUsageLog(async_session)
    await log.record(_row("run-1"))
    await log.record(_row("run-2"))
    await log.record(_row("run-2"))  # a repeated run id changes nothing
    events = await _stored()
    assert [e.run_id for e in events] == ["run-1", "run-2"]
    assert len({e.request_id for e in events}) == 1


async def test_old_usage_records_are_purged_a_batch_at_a_time():
    await _wipe()
    log = PostgresUsageLog(async_session)
    now = datetime.now(timezone.utc)
    await log.record(_row("old", started_at=now - timedelta(days=91)))
    await log.record(_row("new", started_at=now - timedelta(days=89)))
    assert await log.purge_once(now=now, retention_days=90) == 1
    assert await log.purge_once(now=now, retention_days=90) == 0
    assert [e.run_id for e in await _stored()] == ["new"]


def test_each_process_has_one_usage_log():
    from app import teams_question_steps
    from app.api import deps

    assert deps.usage_log() is deps.usage_log()
    assert isinstance(teams_question_steps.USAGE_LOG, PostgresUsageLog)


async def test_the_purge_deletes_a_tenants_usage_records():
    cc = "usagelogpurge372"
    async with async_session() as db:
        await db.execute(delete(AgentUsageEvent).where(AgentUsageEvent.customer_code == cc))
        await db.execute(delete(Customer).where(Customer.customer_code == cc))
        db.add(Customer(customer_code=cc, name="usage log probe", timezone="Europe/London"))
        await db.commit()
    await PostgresUsageLog(async_session).record({**_row("run-p"), "tenant": cc})
    assert len(await _stored(cc)) == 1
    async with async_session() as db:
        assert await purge_logspace(db, cc)
        await db.commit()
    assert await _stored(cc) == []
