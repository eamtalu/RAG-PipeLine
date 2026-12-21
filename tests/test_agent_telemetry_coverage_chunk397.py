"""Chunk 397: the check that telemetry is complete before routing is switched on.

Over a period, every request must have a usage event with a known outcome, and every run that
called the classifier must have what it decided on its trace. The check reads ids, outcomes and
event kinds only: no question, no answer.
"""

import json

from app.services.agent_usage.coverage import coverage

INTENT = {"kind": "intent", "detail": json.dumps({"scope": "in_scope", "scores": {"scope": {}}})}
CLASSIFY = {"purpose": "ask.classify", "ok": True}


def _usage(request_id, outcome="answered", run_id=None):
    return {"request_id": request_id, "run_id": run_id or f"run-{request_id}", "outcome": outcome}


def _trace(request_id, *, calls=(CLASSIFY,), events=(INTENT,)):
    return {"trace_id": f"t-{request_id}", "request_id": request_id,
            "model_calls": list(calls), "events": list(events)}


def test_a_complete_period_passes():
    found = coverage(request_ids=["a", "b", "c"],
                     usage=[_usage("a"), _usage("b", "fixed_reply"), _usage("c", "clarified")],
                     traces=[_trace("a"), _trace("c")])
    assert found["is_complete"] is True
    assert found["requests"] == 3 and found["requests_with_usage"] == 3
    assert found["classifier_runs"] == 2 and found["classifier_runs_with_scores"] == 2
    assert found["by_outcome"] == {"answered": 1, "clarified": 1, "fixed_reply": 1}


def test_a_request_with_no_usage_event_is_named():
    found = coverage(request_ids=["a", "b"], usage=[_usage("a")], traces=[_trace("a"), _trace("b")])
    assert found["is_complete"] is False and found["missing_usage"] == ["b"]


def test_a_request_seen_only_on_a_trace_counts_as_a_request():
    found = coverage(request_ids=[], usage=[], traces=[_trace("z")])
    assert found["requests"] == 1 and found["missing_usage"] == ["z"]


def test_two_attempts_are_one_request_and_two_runs():
    found = coverage(request_ids=["a"], usage=[_usage("a", "failed", "r1"), _usage("a", run_id="r2")],
                     traces=[])
    assert found["is_complete"] is True and found["requests"] == 1 and found["runs"] == 2
    assert found["retried_requests"] == 1


def test_an_unknown_or_empty_outcome_fails():
    found = coverage(request_ids=["a", "b"], usage=[_usage("a", ""), _usage("b", "maybe")], traces=[])
    assert found["is_complete"] is False and found["bad_outcome"] == ["run-a", "run-b"]


def test_a_classifier_run_with_no_decision_on_its_trace_is_named():
    silent = _trace("a", events=())
    failed = _trace("b", events=({"kind": "classifier_failed", "detail": "schema"},))
    no_scores = _trace("c", events=({"kind": "intent", "detail": json.dumps({"scope": "in_scope"})},))
    unread = _trace("d", events=({"kind": "intent", "detail": "not json"},))
    found = coverage(request_ids=["a", "b", "c", "d"],
                     usage=[_usage(r) for r in "abcd"], traces=[silent, failed, no_scores, unread])
    assert found["is_complete"] is False
    assert found["missing_scores"] == ["t-a", "t-c", "t-d"]  # a recorded failure is a decision
    assert found["classifier_runs"] == 4 and found["classifier_failures"] == 1


def test_a_run_that_did_not_call_the_classifier_needs_no_scores():
    found = coverage(request_ids=["a"], usage=[_usage("a")], traces=[_trace("a", calls=(), events=())])
    assert found["is_complete"] is True and found["classifier_runs"] == 0


def test_an_empty_period_is_not_called_complete():
    found = coverage(request_ids=[], usage=[], traces=[])
    assert found["is_complete"] is False and found["requests"] == 0


# ── the script, on the test database ────────────────────────────────────────


async def test_the_script_reads_a_window_and_says_what_is_missing(capsys):
    import uuid
    from datetime import datetime, timezone

    from sqlalchemy import delete

    from app.config.database import async_session
    from app.persistence.models.agent_trace import AgentTrace
    from app.persistence.models.agent_usage_event import AgentUsageEvent
    from app.persistence.models.teams_conversation_turn import TeamsConversationTurn
    from scripts import check_telemetry_coverage as script
    from tests.test_agent_earlier_query_details_chunk261 import _trace as stored_trace

    cc, now = "test_c397", datetime.now(timezone.utc)

    async def wipe():
        async with async_session() as db:
            for model in (AgentTrace, AgentUsageEvent, TeamsConversationTurn):
                await db.execute(delete(model).where(model.customer_code == cc))
            await db.commit()

    await wipe()
    try:
        async with async_session() as db:
            for job in ("job-1", "job-2"):
                db.add(TeamsConversationTurn(conversation_id="c", customer_code=cc,
                                             role="assistant", content="x", job_id=job))
            db.add(AgentUsageEvent(run_id=uuid.uuid4().hex, request_id="job-1", customer_code=cc,
                                   user_id="u", task="ask.answer", agent="analyst", started_at=now,
                                   latency_ms=1, outcome="answered", model_calls=[]))
            trace = stored_trace(cc, "job-1", [])
            trace.model_calls, trace.events = [CLASSIFY], [INTENT]
            db.add(trace)
            await db.commit()
        assert await script.main(cc, 1.0, 100) == 1
        printed = capsys.readouterr().out
        assert "requests: 2, with a usage event: 1" in printed
        assert "requests with no usage event: 1: job-2" in printed and "NOT COMPLETE" in printed
        assert "classifier runs: 1, with scores: 1" in printed
        assert await script.main(cc, 1.0, 0) == 2  # too many rows for the limit
    finally:
        await wipe()
