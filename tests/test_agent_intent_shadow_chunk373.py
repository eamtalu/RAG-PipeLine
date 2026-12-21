"""Shadow mode (chunk 373): the classifier runs beside the answer and only records.

With `AGENT_CLASSIFIER_MODE=shadow` every admitted question is also scored by the classifier,
at the same time as today's recipe answers it. The answer never changes and never waits longer
than the classifier's own time limit. What the classifier would have decided, or why it failed,
is written into the run's trace, and its model call is accounted under its own purpose.
"""

import dataclasses
import json

from langchain_core.messages import AIMessage

from app.agent.gateway import run_request, snapshot_settings
from app.agent.gateway.provider_policy import parse_provider_policy
from app.agent.gateway.routes import parse_routes
from app.agent.gateway.shadow import ShadowClassifier, classifier_candidates
from app.agent.intent.threshold_table import parse_thresholds
from app.agent.router.router import ModelRouter
from tests.agent_helpers import analytics_runtime, request_for
from tests.test_agent_intent_chunk373 import _raw
from tests.test_agent_model_router_chunk167 import PRIMARY, _factory
from tests.test_agent_run_deadline_chunk155 import HangingModel
from tests.test_agent_usage_log_chunk372 import RecordingLog, Refusing
from tests.test_analytics_agent_chunk124 import (  # noqa: F401 - autouse fixture
    CC,
    ScriptedModel,
    clean,
)

SMALL = "ollama:small"
ROUTES = '{"ask.classify": {"small": ["%s"]}}' % SMALL


def _settings(mode: str = "shadow", *, routes: str = ROUTES, policy: str = "", timeout: float = 3.0,
              thresholds: str = ""):
    rs = snapshot_settings()
    return dataclasses.replace(
        rs, model=dataclasses.replace(rs.model, name=PRIMARY, fallback_models=(), gate_model=""),
        routes=parse_routes(routes), provider_policy=parse_provider_policy(policy),
        classifier_mode=mode, classifier_timeout_seconds=timeout,
        classifier_thresholds=parse_thresholds(thresholds))


def _answering() -> ScriptedModel:
    return ScriptedModel(script=[AIMessage(content="in_scope"), AIMessage(content="Fine.")], seen=[])


def _classifying(args=None) -> ScriptedModel:
    call = {"id": "c1", "name": "record_scores",
            "args": args if args is not None else _raw(focus={"standalone": 1.0},
                                                      has_reference=0.1)}
    return ScriptedModel(script=[AIMessage(content="", tool_calls=[call])], seen=[])


async def _run(monkeypatch, models: dict, *, usage_log=None, admission=None, **settings):
    asked = _factory(monkeypatch, models)
    result = await run_request(
        request_for(CC, "how many shorts today?"), runtime=analytics_runtime(CC),
        run_settings=_settings(**settings), classifier=ShadowClassifier(ModelRouter()),
        usage_log=usage_log, admission=admission)
    return result, asked


def _events(result, kind: str) -> list[dict]:
    return [event for event in result.trace.events if event["kind"] == kind]


async def test_with_the_mode_off_no_classifier_model_is_built(monkeypatch):
    result, asked = await _run(monkeypatch, {PRIMARY: _answering()}, mode="off")
    assert result.answer == "Fine." and asked == [PRIMARY]
    assert not _events(result, "intent") and not _events(result, "classifier_failed")


async def test_in_shadow_the_answer_is_unchanged_and_the_decision_is_traced(monkeypatch):
    result, asked = await _run(monkeypatch, {PRIMARY: _answering(), SMALL: _classifying()})
    assert result.answer == "Fine." and sorted(asked) == sorted([PRIMARY, SMALL])
    (event,) = _events(result, "intent")
    decided = json.loads(event["detail"])
    assert (decided["scope"], decided["work"], decided["focus"]) == ("in_scope", "lookup", "standalone")
    assert decided["capabilities"] == ["analytics"]
    assert decided["classifier_model"] == SMALL and decided["mode"] == "shadow"
    assert decided["thresholds_version"] == "untuned" and decided["instructions_version"] == "3"
    assert round(decided["scores"]["work"]["lookup"], 6) == 0.82


async def test_the_classifiers_call_is_accounted_under_its_own_purpose(monkeypatch):
    log = RecordingLog()
    await _run(monkeypatch, {PRIMARY: _answering(), SMALL: _classifying()}, usage_log=log)
    (row,) = log.rows
    purposes = {(call["model"], call["purpose"]): call["calls"] for call in row["model_calls"]}
    assert purposes == {(PRIMARY, "ask.answer"): 2, (SMALL, "ask.classify"): 1}


async def test_a_classifier_failure_in_shadow_is_only_recorded(monkeypatch):
    prose = ScriptedModel(script=[AIMessage(content="It is a lookup.")], seen=[])
    result, _ = await _run(monkeypatch, {PRIMARY: _answering(), SMALL: prose})
    assert result.answer == "Fine."
    (event,) = _events(result, "classifier_failed")
    assert event["detail"] == "schema" and not _events(result, "intent")


async def test_a_hanging_classifier_never_holds_the_answer_past_its_time_limit(monkeypatch):
    hanging = HangingModel(script=[], seen=[])
    result, _ = await _run(monkeypatch, {PRIMARY: _answering(), SMALL: hanging}, timeout=0.05)
    assert result.answer == "Fine." and hanging.was_cancelled
    assert _events(result, "classifier_failed")[0]["detail"] == "timeout"


async def test_a_classifier_model_the_tenant_forbids_is_never_built(monkeypatch):
    routes = '{"ask.classify": {"small": ["bedrock_converse:tiny"]}}'
    result, asked = await _run(monkeypatch, {PRIMARY: _answering()}, routes=routes,
                               policy='{"*": {"providers": ["ollama"]}}')
    assert result.answer == "Fine." and asked == [PRIMARY]
    assert _events(result, "classifier_failed")[0]["detail"] == "no_model"


def test_without_a_route_the_classifier_uses_the_gate_model_or_the_runs_own():
    plain = _settings(routes="")
    assert classifier_candidates(plain) == (PRIMARY,)
    with_gate = dataclasses.replace(plain, model=dataclasses.replace(plain.model, gate_model=SMALL))
    assert classifier_candidates(with_gate) == (SMALL, PRIMARY)
    assert classifier_candidates(_settings()) == (SMALL,)


async def test_a_question_refused_by_a_quota_is_never_classified(monkeypatch):
    result, asked = await _run(monkeypatch, {}, admission=Refusing())
    assert result.stop_reason == "declined" and asked == []
