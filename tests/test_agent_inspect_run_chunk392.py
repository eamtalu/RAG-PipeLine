"""Chunk 392: one run can be read from the question to the answer in the trace viewer.

With routing on, the trace records what the classifier decided, what the plan was (agent,
tier, tools shown and withheld) and which earlier subject was carried. `scripts/trace_review.py
show <trace id>` prints those as plain lines between the question and the model and tool calls.
The records hold fields only: no earlier question and no earlier answer.
"""

import json
from datetime import datetime, timedelta, timezone

from app.agent.gateway.memory import subject_row
from app.services.agent_traces import review
from tests.test_agent_focus_subjects_chunk380 import _subject
from tests.test_agent_intent_shadow_chunk373 import CC, _events, clean  # noqa: F401
from tests.test_agent_mode_on_chunk385 import _answer, _ask, _scores
from tests.test_agent_subject_memory_chunk381 import MemoryStore


def _store() -> MemoryStore:
    recently = datetime.now(timezone.utc) - timedelta(minutes=5)
    row = subject_row(_subject(7, typed=("route",), route="14", day="2026-12-17"), tenant=CC,
                      conversation_id="conv-1", partition="", user_id="test-user")
    return MemoryStore([{**row, "asked_at": recently}])


def _detail(result, kind: str) -> dict:
    (event,) = _events(result, kind)
    return json.loads(event["detail"])


# ── what the trace records ──────────────────────────────────────────────────


async def test_an_answered_question_records_its_plan(monkeypatch):
    result, _, _ = await _ask(monkeypatch, _scores(), allowed_permissions=frozenset({"ask"}))
    plan = _detail(result, "plan")
    assert (plan["outcome"], plan["agent"], plan["tier"]) == ("answer", "analyst", "fast")
    assert plan["tool_groups"] == ["analytics", "presentation"] and plan["focus"] is None
    assert "aggregate_releases" in plan["tools_shown"] and plan["tools_withheld"] == []
    assert plan["earlier_turns_sent"] == 0


async def test_a_carried_subject_is_recorded_as_fields(monkeypatch):
    classifier = _scores(focus={"s7": 0.92, "standalone": 0.08}, has_reference=0.9)
    earlier = [{"role": "assistant", "content": "an earlier answer with 1,240 in it"}]
    result, _, _ = await _ask(monkeypatch, classifier, _answer(), question="and the day before?",
                              store=_store(), prior_turns=earlier, conversation_id="conv-1")
    context = _detail(result, "context")
    assert context["subject"] == "s7" and "route=14" in context["fields"]
    assert context["source"] == "classifier"
    assert "1,240" not in json.dumps([e for e in result.trace.events])


async def test_a_fixed_reply_records_why_no_model_answered(monkeypatch):
    result, _, _ = await _ask(
        monkeypatch, _scores(), question="/create-user Sam", command_tool="propose_create_user",
        allowed_permissions=frozenset({"ask"}))
    plan = _detail(result, "plan")
    assert plan["outcome"] == "no_permission" and plan["tools_withheld"] == ["propose_create_user"]
    declined = await _ask(monkeypatch, _scores(scope={"in_scope": 0.02, "meta": 0.02,
                                                      "out_of_scope": 0.96}))
    assert _detail(declined[0], "plan")["outcome"] == "decline"


# ── how the viewer prints it ────────────────────────────────────────────────


def _run() -> dict:
    intent = {"mode": "on", "scope": "in_scope", "work": "lookup", "capabilities": ["analytics"],
              "focus": "s7", "classifier_model": "bedrock_converse:haiku",
              "thresholds_version": "haiku/1", "instructions_version": "3",
              "needs_clarification": False, "is_unsupported_candidate": False, "scores": {}}
    plan = {"outcome": "answer", "agent": "analyst", "tier": "fast", "tool_groups": ["analytics"],
            "focus": "s7", "command_tool": None, "tools_shown": ["aggregate_releases"],
            "tools_withheld": ["propose_create_user"], "earlier_turns_sent": 0}
    context = {"subject": "s7", "source": "classifier",
               "fields": "site=BRI | the person named: route=14 | 5 min ago"}
    return {
        "trace_id": "t1", "started_at": datetime(2026, 12, 21, 10, 0, tzinfo=timezone.utc),
        "principal_id": "u-7",
        "role_code": "supervisor", "trigger": "ask", "stop_reason": "end_turn", "iterations": 1,
        "duration_ms": 2100, "question": "and the day before?", "answer": "14 the day before.",
        "model_calls": [
            {"round": 1, "model": "bedrock_converse:haiku", "ms": 900, "ok": True,
             "input_tokens": 1700, "output_tokens": 250, "at_ms": 950, "purpose": "ask.classify"},
            {"round": 2, "model": "bedrock_converse:qwen", "ms": 800, "ok": True,
             "input_tokens": 9000, "output_tokens": 60, "at_ms": 2000},
        ],
        "tool_calls": [], "guards": [], "steps": [],
        "events": [{"kind": "intent", "detail": json.dumps(intent), "at_ms": 960},
                   {"kind": "plan", "detail": json.dumps(plan), "at_ms": 961},
                   {"kind": "context", "detail": json.dumps(context), "at_ms": 962}],
    }


def test_the_timeline_reads_from_the_question_through_the_classifier_to_the_answer():
    lines = review.timeline(_run())
    text = "\n".join(lines)
    assert lines[1] == "question: and the day before?" and lines[-1] == "answer: 14 the day before."
    assert "model round 1 bedrock_converse:haiku 900 ms ok in=1700 out=250 for ask.classify" in text
    assert ("classifier: in_scope, work lookup, tools analytics, focus s7 "
            "(bedrock_converse:haiku, thresholds haiku/1, instructions 3)") in text
    assert "plan: answer by analyst on the fast tier; tool groups analytics; subject s7" in text
    assert "tools shown: aggregate_releases" in text
    assert "tools withheld by permissions: propose_create_user" in text
    assert "context: subject s7 chosen by the classifier: site=BRI | the person named: route=14" in text
    assert "earlier turns sent to the answer model: 0" in text
    # in the order things happened
    order = [text.index(part) for part in ("for ask.classify", "classifier:", "plan:", "context:",
                                           "model round 2")]
    assert order == sorted(order)


def test_a_classifier_failure_and_an_unknown_event_are_still_printed():
    run = _run()
    run["events"] = [{"kind": "classifier_failed", "detail": "schema", "at_ms": 5},
                     {"kind": "retry", "detail": "ungrounded", "at_ms": 6},
                     {"kind": "plan", "detail": "not json", "at_ms": 7}]
    text = "\n".join(review.timeline(run))
    assert "classifier failed: schema" in text and "event retry: ungrounded" in text
    assert "event plan: not json" in text
