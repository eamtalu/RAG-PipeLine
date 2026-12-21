"""What the gateway needs from the outside, as roles: the runtime, the stores and the usage log."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Mapping, Protocol, Sequence

from app.agent.contracts import AgentRequest, AgentResult, ExecutionContext


class AgentRuntime(Protocol):
    async def run(
        self,
        context: ExecutionContext,
        request: AgentRequest,
        prior_turns: Sequence[dict] = (),
        *,
        trace: Any = None,
    ) -> AgentResult:
        """Answer the request under the context; prior turns are the channel's, oldest first."""
        ...

    #: the agent's profile: its namespaces and its decline text are read when a request is routed
    profile: Any

    def shown_tools(self, request: AgentRequest) -> tuple[Sequence[Any], Sequence[str]]:
        """The tool specs this request would be shown, and the names of the planned ones its
        person's permissions took away; nothing is bound and nothing runs."""
        ...


class TraceStore(Protocol):
    async def save(self, row: Mapping[str, Any]) -> None:
        """Keep one run's record (`TraceRecord.as_row()`); a repeated trace id is a no-op."""
        ...


class Admission(Protocol):
    async def admit(
        self, *, tenant: str, user_id: str, trace_id: str, deadline_at: datetime, now: datetime
    ) -> str | None:
        """None when the run may start, else the limit it would exceed; admitted runs count."""
        ...

    async def release(self, *, tenant: str, trace_id: str) -> None:
        """Free the run's in-flight slot; a run never admitted is a no-op."""
        ...


class UsageLog(Protocol):
    async def record(self, row: Mapping[str, Any]) -> None:
        """Keep one run's usage record (`usage_event_row`); a repeated run id is a no-op."""
        ...


class SubjectStore(Protocol):
    async def save(self, row: Mapping[str, Any], *, data_scope: Any) -> None:
        """Keep one run's focus subject (`subject_row`) with the sites the run could read,
        taken from its data scope; a repeated request id is a no-op."""
        ...

    async def recent(
        self, *, tenant: str, conversation_id: str, partition: str, data_scope: Any, limit: int
    ) -> Sequence[Mapping[str, Any]]:
        """The conversation's newest subject rows, newest first, at most `limit`, and only
        those whose every covered site the data scope may see today."""
        ...


class ChoiceStore(Protocol):
    async def open(self, row: Mapping[str, Any], *, data_scope: Any) -> None:
        """Keep one open clarification card (`open_choice`) with the view it was asked in,
        taken from the data scope."""
        ...

    async def close_open(self, *, tenant: str, conversation_id: str, partition: str) -> None:
        """Close every card still open in the conversation, so its buttons stop working."""
        ...


class UsageStore(Protocol):
    async def add(self, rows: Sequence[Mapping[str, Any]]) -> None:
        """Add each row's counters into its (tenant, day, provider, model) row, creating it."""
        ...
