"""A tool as data, and a namespace as a family of tools with one runner."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Literal, Mapping

from langchain_core.tools import BaseTool

from app.agent.contracts import AgentRequest, ExecutionContext

#: Runs one tool call: the tenant is joined from the context inside, never taken from the args.
ToolRunner = Callable[[ExecutionContext, AgentRequest, str, Mapping[str, Any]], Awaitable[str]]
#: Checks a governed call against the caller's effective scope before it runs: None to allow,
#: else the refusal's fields ("error", and the stable "unsupported" reason and "detail") (Gate 2
#: step J: the executor checks access, not only the tool).
Authorizer = Callable[[ExecutionContext, AgentRequest, str, Mapping[str, Any]],
                      Awaitable["Mapping[str, Any] | None"]]
#: Says what the records a namespace reads are, for the question frame; may refuse the context.
Describer = Callable[[ExecutionContext, AgentRequest], "str | None"]

_NAMESPACE = re.compile(r"^[a-z][a-z0-9_.]*$")


@dataclass(frozen=True, slots=True)
class ToolSpec:
    """One tool: its model-visible name and schema, plus what the executor needs to know."""

    namespace: str
    name: str  # the name the model sees; providers accept [a-zA-Z0-9_-]{1,64}
    description: str
    input_schema: Mapping[str, Any] = field(hash=False)
    side_effects: bool = False
    cost_class: Literal["read", "compute", "write"] = "read"
    timeout_seconds: float | None = None
    sensitive_args: bool = False
    #: How often in a row the tool can be useful, counted since the last call of a tool without
    #: a limit; None for a data tool. A drawing tool carries a small number, so a model that
    #: keeps redrawing the same data is stopped, while one that reads again may draw again
    #: (chunk 256).
    max_calls_per_run: int | None = None
    #: Whether the tool is refused at once after a data result that says its picture is already
    #: drawn (ALREADY_DRAWN_MARKER in the result): a table or chart of a grid the page draws as a
    #: heat map by itself (chunk 259).
    refused_when_already_drawn: bool = False
    #: The permission a person needs to be shown this tool (chunk 384), in the host's own
    #: words, e.g. "manage_users". None = shown to everyone; the tool still checks for itself.
    needs: str | None = None
    #: The dictionary definition a governed tool serves (Gate 2 step J): "resolved" when it
    #: resolves a published key from its input, a fixed key otherwise; None for a tool that
    #: gives no governed business answer, such as a lookup by id. The executor checks every
    #: successful result of a governed tool names its definition (`governed.py`).
    governed_definition: str | None = None

    @classmethod
    def from_dict(cls, namespace: str, raw: Mapping[str, Any]) -> ToolSpec:
        """The spec of a tool module's dict, unchanged.

        >>> ToolSpec.from_dict("t", {"name": "a", "description": "d", "input_schema": {}}).name
        'a'
        """
        return cls(
            namespace=namespace,
            name=raw["name"],
            description=raw["description"],
            input_schema=raw["input_schema"],
            governed_definition=raw.get("governed_definition"),
        )

    def as_dict(self) -> dict:
        """The three keys `wrap_tool` reads, the shape the tool modules have always used."""
        return {
            "name": self.name,
            "description": self.description,
            "input_schema": self.input_schema,
        }


@dataclass(frozen=True, slots=True)
class Namespace:
    """A family of tools that share one runner, plus the exact text the model is given for them."""

    name: str
    specs: tuple[ToolSpec, ...]
    runner: ToolRunner
    tool_text: str = ""
    describe: Describer | None = None
    #: The scope check the executor runs before any governed tool of this namespace; a namespace
    #: with a governed tool and no check has its governed calls refused (`registry.py`).
    authorize: Authorizer | None = None

    def __post_init__(self) -> None:
        if not _NAMESPACE.match(self.name):
            raise ValueError(f"namespace name {self.name!r} must match {_NAMESPACE.pattern}")
        seen: set[str] = set()
        for spec in self.specs:
            if spec.namespace != self.name:
                raise ValueError(
                    f"tool {spec.name!r} belongs to {spec.namespace!r}, not {self.name!r}"
                )
            if spec.name in seen:
                raise ValueError(f"namespace {self.name!r} lists the tool {spec.name!r} twice")
            seen.add(spec.name)


@dataclass(frozen=True, slots=True)
class ToolSet:
    """The bound tools for one run, their schemas as text, and what the records are."""

    tools: tuple[BaseTool, ...]
    tool_text: (
        str  # schemas and recipes as text: numbers in them were given to the model, not invented
    )
    scope_description: str | None = None
    #: How often each limited tool was called since the last unlimited one; the executor counts
    #: here (chunk 256). The dict is this run's own.
    call_counts: dict[str, int] = field(default_factory=dict, hash=False, compare=False)
    #: The planned tools left out because the person lacks their permission (chunk 384), so
    #: that "you may not do that" can be told apart from "nothing can do that".
    withheld: tuple[str, ...] = ()

    def start_draft(self) -> None:
        """Forget the counts, because a new draft of the answer may draw again."""
        self.call_counts.clear()
