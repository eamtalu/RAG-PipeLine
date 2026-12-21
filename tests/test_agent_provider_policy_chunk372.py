"""The customer's provider and region rules (chunk 372): applied before any model is picked.

`AGENT_PROVIDER_POLICY` says, per tenant, which providers and regions may see that tenant's
questions. A model outside the rules is skipped at pick time, so it is never built or called:
not as the primary, not as a fallback, not as the gate's cheaper model.
"""

import dataclasses
import logging

import pytest
from langchain_core.messages import AIMessage

from app.agent.contracts import ProviderRules
from app.agent.gateway import run_request, snapshot_settings
from app.agent.gateway.context import build_context
from app.agent.gateway.provider_policy import parse_provider_policy, rules_for
from app.agent.router.policy import ModelNeeds, ModelPolicy
from app.agent.router.router import ModelRouter
from tests.agent_helpers import analytics_runtime, request_for
from tests.test_agent_model_router_chunk167 import FailingModel, _factory, _model_settings
from tests.test_analytics_agent_chunk124 import (  # noqa: F401 - autouse fixture
    CC,
    ScriptedModel,
    clean,
)

LOCAL, HOSTED, CHEAP = "ollama:primary", "bedrock_converse:fb", "ollama:cheap"
POLICY = ModelPolicy(needs=ModelNeeds(tools=True, context_tokens=16000), gate="cheap")
BEDROCK_ONLY = ProviderRules(providers=frozenset({"bedrock"}))


def _run_settings(policy: str = "", **model):
    rs = snapshot_settings()
    return dataclasses.replace(rs, model=_model_settings(**model),
                               provider_policy=parse_provider_policy(policy))


# ============================================================ 1. the policy as data


def test_an_empty_setting_allows_everything():
    assert parse_provider_policy("") == {}
    rules = rules_for({}, "acme")
    assert rules.allows("ollama", "local") and rules.allows("bedrock", "eu-west-2")


def test_a_tenants_own_rules_win_over_the_default():
    policy = parse_provider_policy(
        '{"*": {"providers": ["bedrock"], "regions": ["eu-west-2"]},'
        ' "acme": {"providers": ["ollama", "bedrock"]}}')
    assert rules_for(policy, "other") == ProviderRules(
        providers=frozenset({"bedrock"}), regions=frozenset({"eu-west-2"}))
    assert rules_for(policy, "acme") == ProviderRules(providers=frozenset({"ollama", "bedrock"}))


def test_rules_refuse_a_provider_or_a_region_they_do_not_list():
    rules = ProviderRules(providers=frozenset({"bedrock"}), regions=frozenset({"eu-west-2"}))
    assert rules.allows("bedrock", "eu-west-2")
    assert not rules.allows("ollama", "local")
    assert not rules.allows("bedrock", "us-east-1")


@pytest.mark.parametrize("raw, said", [
    ("{oops", "is not valid JSON"),
    ('["bedrock"]', "must be a JSON object"),
    ('{"*": ["bedrock"]}', "must be an object with providers and/or regions"),
    ('{"*": {"models": ["x"]}}', "must be an object with providers and/or regions"),
    ('{"*": {"providers": "bedrock"}}', "providers must be a list of names"),
    ('{"*": {"providers": ["bedrok"]}}', "unknown provider 'bedrok'"),
    ('{"*": {"regions": [""]}}', "regions must be a list of names"),
])
def test_a_malformed_policy_is_refused_by_the_settings_name(raw, said):
    with pytest.raises(ValueError, match="AGENT_PROVIDER_POLICY") as refused:
        parse_provider_policy(raw)
    assert said in str(refused.value)


def test_the_context_carries_the_rules_of_the_requests_tenant():
    settings = _run_settings('{"%s": {"providers": ["bedrock"]}}' % CC)
    assert build_context(request_for(CC, "hi"), settings).provider_rules == BEDROCK_ONLY
    assert build_context(request_for("other", "hi"), settings).provider_rules == ProviderRules()


# ============================================================ 2. the router obeys them


def test_a_model_outside_the_rules_is_skipped_with_a_line(caplog):
    settings = _model_settings(LOCAL, fallbacks=(HOSTED,))
    with caplog.at_level(logging.WARNING):
        choice = ModelRouter().pick(POLICY, settings, rules=BEDROCK_ONLY)
    assert (choice.model, choice.fallbacks) == (HOSTED, ())
    assert any("agent.router.skipped" in r.getMessage() and "not allowed" in r.getMessage()
               for r in caplog.records)


def test_no_allowed_model_is_a_named_error():
    with pytest.raises(ValueError, match="no model can serve"):
        ModelRouter().pick(POLICY, _model_settings(LOCAL), rules=BEDROCK_ONLY)


def test_a_gate_model_outside_the_rules_is_replaced_by_the_pinned_model():
    settings = _model_settings(HOSTED, gate_model=CHEAP)
    assert ModelRouter().pick(POLICY, settings).gate_model == CHEAP
    assert ModelRouter().pick(POLICY, settings, rules=BEDROCK_ONLY).gate_model == HOSTED


# ============================================================ 3. a run never reaches them


async def test_a_forbidden_fallback_is_never_built_when_the_primary_fails(monkeypatch):
    primary = FailingModel(script=[], seen=[], fail_at=1)
    asked = _factory(monkeypatch, {HOSTED: primary})
    with pytest.raises(RuntimeError, match="503"):
        await run_request(
            request_for(CC, "hi"), runtime=analytics_runtime(CC),
            run_settings=_run_settings('{"*": {"providers": ["bedrock"]}}', name=HOSTED,
                                       fallbacks=(LOCAL,)))
    assert asked == [HOSTED]


async def test_a_forbidden_primary_is_never_built_and_the_allowed_fallback_answers(monkeypatch):
    fallback = ScriptedModel(script=[AIMessage(content="in_scope"), AIMessage(content="Fine.")],
                             seen=[])
    asked = _factory(monkeypatch, {HOSTED: fallback})
    result = await run_request(
        request_for(CC, "hi"), runtime=analytics_runtime(CC),
        run_settings=_run_settings('{"*": {"providers": ["bedrock"]}}', name=LOCAL,
                                   fallbacks=(HOSTED,), gate_model=CHEAP))
    assert result.answer == "Fine." and asked == [HOSTED]
