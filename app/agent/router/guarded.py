"""The guard as a chat model: every call of the gate and of the tool-bound loop goes through it.

LangChain's `create_agent` requires a `BaseChatModel` and calls `bind_tools` on it, then
`ainvoke` on what comes back, once per loop step; the topic gate calls `ainvoke` on the model
itself. `GuardedChatModel` wraps the real model for both paths and `GuardedRunnable` wraps the
bound runnable, so no call reaches a provider without the provider's guard. Both paths send
`scrub_outbound(messages)`, so a secret in a question, a subject or a tool result never leaves.
The sync path delegates unguarded: the agent only runs async.
"""

from __future__ import annotations

from typing import Any, Sequence

from langchain_core.language_models import BaseChatModel, LanguageModelInput
from langchain_core.messages import AIMessage, BaseMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.runnables import Runnable, RunnableConfig

from app.agent.router.cache_point import mark_fixed_front
from app.agent.router.health import ProviderGuard
from app.agent.router.outbound import scrub_outbound


class GuardedRunnable(Runnable[LanguageModelInput, AIMessage]):
    """The tool-bound model of a run, each `ainvoke` under the provider's guard."""

    def __init__(self, inner: Runnable, guard: ProviderGuard, timeout_seconds: float, on_call=None,
                 cache_style: str | None = None):
        self.inner, self.guard, self.timeout_seconds = inner, guard, timeout_seconds
        self.on_call = on_call
        self.cache_style = cache_style  # how to mark the fixed front; None = no mark

    def invoke(
        self, input: LanguageModelInput, config: RunnableConfig | None = None, **kwargs: Any
    ):
        return self.inner.invoke(input, config, **kwargs)

    async def ainvoke(
        self, input: LanguageModelInput, config: RunnableConfig | None = None, **kwargs: Any
    ) -> AIMessage:
        """One model turn of the tool loop, run under the provider's guard.

        (the messages so far) -> AIMessage with the next tool call or the answer ;
        (the provider hangs past the timeout) -> ModelCallTimeout
        """
        # The mark goes on after the scrub, so that the scrub never has to understand it.
        outbound = mark_fixed_front(scrub_outbound(input), self.cache_style)
        return await self.guard.call(
            lambda: self.inner.ainvoke(outbound, config, **kwargs),
            timeout_seconds=self.timeout_seconds,
            on_call=self.on_call,
        )


class GuardedChatModel(BaseChatModel):
    """The pinned model of a run with its provider's guard around every async call."""

    inner: Any
    guard: Any
    timeout_seconds: float
    model_name: str = ""  # the model string, for the accounting
    on_call: Any = None  # called per attempt with provider, model, ms, ok, usage
    #: set only for an answer model the settings name: its tool-bound calls mark the fixed
    #: front for the provider's prompt cache. The call without tools (the gate) never does.
    cache_style: str | None = None

    @property
    def _llm_type(self) -> str:
        return f"guarded-{self.inner._llm_type}"

    def _generate(self, messages: list[BaseMessage], stop=None, run_manager=None, **kwargs):
        message = self.inner.invoke(messages, stop=stop, **kwargs)
        return ChatResult(generations=[ChatGeneration(message=message)])

    async def _agenerate(self, messages: list[BaseMessage], stop=None, run_manager=None, **kwargs):
        """One call of the model without tools (the topic gate uses it), under the guard.

        ([system prompt, "Message: thanks"]) -> ChatResult holding the reply "meta", and one
        on_call report (provider, model, ms, ok, usage)
        """
        outbound = scrub_outbound(messages)
        message = await self.guard.call(
            lambda: self.inner.ainvoke(outbound, stop=stop, **kwargs),
            timeout_seconds=self.timeout_seconds,
            on_call=self._report,
        )
        return ChatResult(generations=[ChatGeneration(message=message)])

    def bind_tools(self, tools: Sequence, **kwargs: Any) -> Runnable[LanguageModelInput, AIMessage]:
        """The inner model bound to the tools, still under the guard."""
        return GuardedRunnable(
            self.inner.bind_tools(tools, **kwargs), self.guard, self.timeout_seconds, self._report,
            cache_style=self.cache_style,
        )

    def _report(self, **call: Any) -> None:
        if self.on_call is not None:
            self.on_call(model=self.model_name, **call)
