"""Chunk 375: what the first requests to real Bedrock models showed, pinned as tests.

Two facts, both checked against the provider on 21 December 2026:
- the newest Claude models refuse a request that sets `temperature`;
- some models (Qwen on Bedrock) cannot be forced to call one tool.
"""

from __future__ import annotations

import pytest
from langchain_core.messages import AIMessage

from app.agent.contracts import ModelSettings
from app.agent.intent.scores import ClassifierFailure
from app.agent.router.providers import adapter_for
from tests.test_agent_classifier_chunk373 import CapturingModel, _score
from tests.test_agent_intent_chunk373 import _raw


def _arguments(model: str) -> dict:
    settings = ModelSettings(name=model, ollama_base_url="", think=False, context_tokens=4000,
                             bedrock_region="eu-west-2", max_tokens=600)
    return adapter_for(model).arguments(settings)


@pytest.mark.parametrize(
    "model_id",
    ["eu.anthropic.claude-haiku-5-5", "eu.anthropic.claude-sonnet-5-5",
     "eu.anthropic.claude-sonnet-5", "eu.anthropic.claude-opus-5-5", "eu.anthropic.claude-opus-5",
     "eu.anthropic.claude-opus-4-8", "eu.anthropic.claude-opus-4-7",
     "global.anthropic.claude-fable-5-2"],
)
def test_a_model_that_refuses_temperature_is_built_without_it(model_id):
    arguments = _arguments(f"bedrock_converse:{model_id}")
    assert "temperature" not in arguments
    assert arguments["region_name"] == "eu-west-2" and arguments["max_tokens"] == 600


@pytest.mark.parametrize(
    "model_id",
    ["eu.anthropic.claude-haiku-4-5-20251001-v1:0", "eu.anthropic.claude-sonnet-4-6",
     "eu.anthropic.claude-opus-4-6-v1", "qwen.qwen3-235b-a22b-2507-v1:0",
     "global.amazon.nova-2-lite-v1:0"],
)
def test_every_other_bedrock_model_still_answers_at_zero_temperature(model_id):
    assert _arguments(f"bedrock_converse:{model_id}")["temperature"] == 0


class UnforceableModel(CapturingModel):
    """A model whose library refuses a forced tool choice, as Qwen on Bedrock does."""

    def bind_tools(self, tools, **kwargs):
        if "tool_choice" in kwargs:
            raise ValueError("Model does not currently support tool_choice.")
        return super().bind_tools(tools, **kwargs)


def _unforceable(reply: AIMessage) -> UnforceableModel:
    return UnforceableModel(script=[reply], seen=[], messages=[], bound=[])


async def test_a_model_that_cannot_be_forced_is_offered_the_form_and_asked_to_use_it():
    call = {"id": "c1", "name": "record_scores", "args": _raw()}
    model = _unforceable(AIMessage(content="", tool_calls=[call]))
    scores = await _score(model)
    (bound,) = model.bound
    assert "tool_choice" not in bound
    assert [tool["name"] for tool in bound["tools"]] == ["record_scores"]
    assert scores.scope["in_scope"] > 0.5


async def test_an_unforced_model_that_answers_in_prose_is_a_schema_failure():
    model = _unforceable(AIMessage(content="There were 14 short releases."))
    with pytest.raises(ClassifierFailure) as failure:
        await _score(model)
    assert failure.value.reason == "schema"


# ── chunk 377: the direct Anthropic route ───────────────────────────────────


def test_a_direct_anthropic_model_names_its_workspace_when_one_is_set():
    settings = ModelSettings(name="anthropic:claude-haiku-5-5", ollama_base_url="", think=False,
                             context_tokens=4000, bedrock_region="eu-west-2", max_tokens=600,
                             anthropic_workspace_id="wrkspc_example")
    arguments = adapter_for(settings.name).arguments(settings)
    assert arguments == {"default_headers": {"anthropic-workspace-id": "wrkspc_example"}}


def test_a_direct_anthropic_model_without_a_workspace_sends_no_such_header():
    assert _arguments("anthropic:claude-haiku-5-5") == {}


def test_the_workspace_never_reaches_another_provider():
    settings = ModelSettings(name="bedrock_converse:qwen.qwen3-32b-v1:0", ollama_base_url="",
                             think=False, context_tokens=4000, bedrock_region="eu-west-2",
                             max_tokens=600, anthropic_workspace_id="wrkspc_example")
    assert "default_headers" not in adapter_for(settings.name).arguments(settings)


def test_the_client_for_direct_anthropic_is_a_listed_requirement():
    from pathlib import Path
    listed = Path(__file__).resolve().parents[1].joinpath("requirements.txt").read_text()
    assert "langchain-anthropic" in listed
