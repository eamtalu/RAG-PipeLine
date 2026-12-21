"""Routes as data (chunk 372): which models may serve a task at a tier.

The operator supplies `ANALYTICS_AGENT_ROUTES`; an empty setting keeps today's model choice
exactly. A tier with no model available moves up through the tiers and never down.
"""

from datetime import datetime, timezone

import pytest

from app.agent.contracts import AgentRequest, ModelSettings, Principal, RunBudgets, RunSettings
from app.agent.gateway.context import build_context
from app.agent.gateway.routes import candidates_for, parse_routes
from app.agent.router.policy import ModelNeeds, ModelPolicy
from app.agent.router.router import ModelRouter

ROUTES = (
    '{"ask.answer": {"fast": ["ollama:small"], "standard": ["ollama:mid"],'
    ' "strong": ["ollama:big", "ollama:mid"]},'
    ' "ask.classify": {"small": ["ollama:tiny"], "fast": ["ollama:small"]}}'
)
TODAY = ("ollama:today", "ollama:spare")


def _settings(routes: str = "") -> RunSettings:
    model = ModelSettings("ollama:today", "", False, 16384, "", 1024, fallback_models=("ollama:spare",))
    return RunSettings(model, RunBudgets(10, 120.0), "", routes=parse_routes(routes))


def _request(**changes) -> AgentRequest:
    base = dict(request_id="r1", tenant="acme", principal=Principal("acme", "u1"),
                profile="analytics", text="how many?", conversation_id=None)
    return AgentRequest(**{**base, **changes})


def test_an_empty_setting_is_an_empty_table():
    assert parse_routes("") == {} and parse_routes("   ") == {}


def test_a_route_table_is_read_per_task_and_tier():
    routes = parse_routes(ROUTES)
    assert routes["ask.answer"]["strong"] == ("ollama:big", "ollama:mid")
    assert routes["ask.classify"]["small"] == ("ollama:tiny",)


@pytest.mark.parametrize("raw, said", [
    ("{not json", "is not valid JSON"),
    ('["a"]', "must be a JSON object"),
    ('{"ask.answer": ["ollama:x"]}', "must map a tier to a list of models"),
    ('{"ask.answer": {"huge": ["ollama:x"]}}', "unknown tier 'huge'"),
    ('{"ask.answer": {"fast": "ollama:x"}}', "must be a list of model strings"),
    ('{"ask.answer": {"fast": [""]}}', "must be a list of model strings"),
])
def test_a_malformed_table_is_refused_by_the_settings_name(raw, said):
    with pytest.raises(ValueError, match="ANALYTICS_AGENT_ROUTES") as refused:
        parse_routes(raw)
    assert said in str(refused.value)


def test_without_routes_the_candidates_are_todays_models():
    assert candidates_for({}, "ask.answer", "fast", default=TODAY) == TODAY


def test_without_a_tier_the_candidates_are_todays_models():
    assert candidates_for(parse_routes(ROUTES), "ask.answer", None, default=TODAY) == TODAY


def test_a_task_the_table_does_not_name_keeps_todays_models():
    assert candidates_for(parse_routes(ROUTES), "workflow.review", "strong", default=TODAY) == TODAY


def test_a_tier_is_followed_by_the_stronger_tiers_and_never_a_weaker_one():
    routes = parse_routes(ROUTES)
    assert candidates_for(routes, "ask.answer", "fast", default=TODAY) == (
        "ollama:small", "ollama:mid", "ollama:big")
    assert candidates_for(routes, "ask.answer", "strong", default=TODAY) == (
        "ollama:big", "ollama:mid")


def test_a_tier_the_task_does_not_list_starts_at_the_next_stronger_one():
    routes = parse_routes(ROUTES)
    assert candidates_for(routes, "ask.answer", "small", default=TODAY) == (
        "ollama:small", "ollama:mid", "ollama:big")
    assert candidates_for(routes, "ask.classify", "standard", default=TODAY) == ()


def test_an_unknown_tier_is_refused():
    with pytest.raises(ValueError, match="unknown tier 'huge'"):
        candidates_for(parse_routes(ROUTES), "ask.answer", "huge", default=TODAY)


def test_the_context_carries_no_candidates_when_routing_is_off():
    context = build_context(_request(), _settings(), now=datetime(2026, 1, 1, tzinfo=timezone.utc))
    assert (context.task, context.tier, context.model_candidates) == ("ask.answer", None, None)


def test_the_context_carries_the_candidates_of_the_requests_task_and_tier():
    context = build_context(_request(tier="standard"), _settings(ROUTES))
    assert context.model_candidates == ("ollama:mid", "ollama:big")
    assert (context.task, context.tier) == ("ask.answer", "standard")


def test_the_router_pins_the_first_of_the_given_candidates():
    policy = ModelPolicy(ModelNeeds(tools=True, context_tokens=16000), gate="primary")
    model = _settings().model
    choice = ModelRouter().pick(policy, model, candidates=("ollama:mid", "ollama:big"))
    assert (choice.model, choice.fallbacks, choice.gate_model) == (
        "ollama:mid", ("ollama:big",), "ollama:mid")


def test_a_routed_run_with_no_model_listed_has_no_candidates_and_is_refused():
    routes = '{"ask.answer": {"small": ["ollama:tiny"]}}'
    context = build_context(_request(tier="strong"), _settings(routes))
    assert context.model_candidates == ()
    policy = ModelPolicy(ModelNeeds(tools=True, context_tokens=16000), gate="primary")
    with pytest.raises(ValueError, match="no model can serve"):
        ModelRouter().pick(policy, _settings().model, candidates=context.model_candidates)


def test_the_router_keeps_todays_candidates_when_none_are_given():
    policy = ModelPolicy(ModelNeeds(tools=True, context_tokens=16000), gate="primary")
    choice = ModelRouter().pick(policy, _settings().model)
    assert (choice.model, choice.fallbacks) == TODAY[:1] + (TODAY[1:],)
