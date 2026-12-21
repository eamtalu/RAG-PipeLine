"""Chunk 374: every payload that leaves for a model provider has its secrets replaced first.

The question was already redacted in the stored record and tool results at the tool; these
tests pin the rule at the one place every provider call passes, the guarded model, so history,
subjects, the model's own earlier tool requests and tool results are all covered.
"""

from __future__ import annotations

from typing import Any

import pytest
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult

from app.agent.contracts import ResilienceSettings
from app.agent.router.guarded import GuardedChatModel
from app.agent.router.health import ProviderGuard
from app.agent.router.outbound import scrub_outbound

SECRET = "hunter2-very-secret"
LEAK = f"GET /m3api?M3Credentials={SECRET}&CONO=100 failed"


class RecordingModel(BaseChatModel):
    """A model that keeps what it was sent, with and without tools."""

    seen: list = []

    @property
    def _llm_type(self) -> str:
        return "recording"

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        self.seen.append(messages)
        return ChatResult(generations=[ChatGeneration(message=AIMessage(content="ok"))])

    def bind_tools(self, tools, **kwargs: Any):
        return self


def _guarded(model: BaseChatModel) -> GuardedChatModel:
    guard = ProviderGuard("bedrock", ResilienceSettings())
    return GuardedChatModel(inner=model, guard=guard, timeout_seconds=5, model_name="bedrock:x")


def _sent_text(model: RecordingModel) -> str:
    return repr(model.seen)


# ── the pure scrub ──────────────────────────────────────────────────────────


def test_a_plain_string_is_scrubbed():
    assert SECRET not in scrub_outbound(LEAK)
    assert "CONO=100" in scrub_outbound(LEAK)


def test_every_message_kind_is_scrubbed():
    messages = [
        SystemMessage(content=f"Subjects: {LEAK}"),
        HumanMessage(content=LEAK),
        AIMessage(content="", tool_calls=[{"name": "t", "args": {"url": LEAK}, "id": "c1"}]),
        ToolMessage(content=LEAK, tool_call_id="c1"),
    ]
    scrubbed = scrub_outbound(messages)
    assert SECRET not in repr(scrubbed)
    assert [type(m) for m in scrubbed] == [type(m) for m in messages]
    assert scrubbed[2].tool_calls[0]["id"] == "c1" and scrubbed[3].tool_call_id == "c1"


def test_text_blocks_are_scrubbed_and_image_blocks_are_left_alone():
    image = {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAAtoken="}}
    message = HumanMessage(content=[{"type": "text", "text": LEAK}, image])
    (scrubbed,) = scrub_outbound([message])
    assert SECRET not in repr(scrubbed)
    assert scrubbed.content[1] == image


def test_a_clean_message_is_passed_on_as_the_same_object():
    message = HumanMessage(content="How many short releases in Brighton today?")
    assert scrub_outbound([message])[0] is message


def test_the_callers_messages_are_never_changed():
    message = AIMessage(content="", tool_calls=[{"name": "t", "args": {"url": LEAK}, "id": "c1"}])
    scrub_outbound([message])
    assert SECRET in message.tool_calls[0]["args"]["url"]


def test_scrubbing_twice_changes_nothing():
    once = scrub_outbound([HumanMessage(content=LEAK)])
    assert scrub_outbound(once)[0] is once[0]


def test_role_and_text_pairs_and_dict_messages_are_scrubbed():
    scrubbed = scrub_outbound([("human", LEAK), {"role": "user", "content": LEAK}])
    assert SECRET not in repr(scrubbed)
    assert scrubbed[0][0] == "human" and scrubbed[1]["role"] == "user"


# ── the one place every provider call passes ────────────────────────────────


@pytest.mark.asyncio
async def test_a_call_without_tools_never_sends_a_secret():
    model = RecordingModel(seen=[])
    await _guarded(model).ainvoke([SystemMessage(content="gate"), HumanMessage(content=LEAK)])
    assert model.seen and SECRET not in _sent_text(model)


@pytest.mark.asyncio
async def test_a_tool_loop_step_never_sends_a_secret():
    model = RecordingModel(seen=[])
    bound = _guarded(model).bind_tools([])
    await bound.ainvoke(
        [
            HumanMessage(content="why did the release fail?"),
            AIMessage(content="", tool_calls=[{"name": "t", "args": {"q": LEAK}, "id": "c1"}]),
            ToolMessage(content=LEAK, tool_call_id="c1"),
        ]
    )
    assert model.seen and SECRET not in _sent_text(model)
