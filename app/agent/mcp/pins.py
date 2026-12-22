"""What a person approved of an MCP server: the server per tenant and its pinned tools.

A tool is pinned to the exact name, description and input schema that were reviewed. Its
version is a fingerprint of those three, so a server that changes what the model would read
changes the version, and the executor refuses the call until the new version is approved again
(plan C8). Whether a tool reads or writes is decided here by the person who pinned it, never
taken from the server's own description or hints.

Example: the test task server `tasks` is approved for tenant "acme" with two tools:
    list_tasks  read   -> offered to the model, run after the pin is rechecked
    create_task write  -> offered only as a proposal; a person approves the exact task first
The same server is not approved for tenant "globex": none of its tools reach a globex run.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from typing import Any, Literal, Mapping, Protocol

from app.agent.capabilities.arguments import KNOWN_KEYWORDS

Effect = Literal["read", "write"]

#: a server's name inside the namespace `mcp.<server>` and the model-visible tool names
SERVER_NAME = re.compile(r"^[a-z][a-z0-9_]{0,23}$")
#: what a pinned tool may be called on its server; the model sees `mcp_<server>_<tool>`
TOOL_NAME = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,35}$")
#: the longest description a pinned tool may carry; the model reads it on every run
MAX_DESCRIPTION = 2000


def tool_version(name: str, description: str, input_schema: Mapping[str, Any]) -> str:
    """The fingerprint of what the model would read of a tool: any change gives a new one.

    >>> a = tool_version("create_task", "Open a task", {"type": "object"})
    >>> a == tool_version("create_task", "Open a task", {"type": "object"})
    True
    >>> a == tool_version("create_task", "Open a task now", {"type": "object"})
    False
    """
    text = json.dumps({"name": name, "description": description, "input_schema": input_schema},
                      sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(text.encode()).hexdigest()


def model_name(server: str, tool: str) -> str:
    """The tool's name as the model sees it, unique across every namespace.

    >>> model_name("tasks", "create_task")
    'mcp_tasks_create_task'
    """
    return f"mcp_{server}_{tool}"


@dataclass(frozen=True, slots=True)
class LiveTool:
    """A tool as a server lists it right now."""

    name: str
    description: str
    input_schema: Mapping[str, Any] = field(hash=False)

    @property
    def version(self) -> str:
        return tool_version(self.name, self.description, self.input_schema)


@dataclass(frozen=True, slots=True)
class PinnedTool:
    """A tool as it was approved: its reviewed text, its effect and its version."""

    name: str
    description: str
    input_schema: Mapping[str, Any] = field(hash=False)
    effect: Effect = "read"
    #: the argument the destination de-duplicates writes on, when the person who pinned the
    #: tool confirmed it does: a write lost in a crash is then retried with the same key.
    #: None = no such guarantee, so an unclear write is never sent again (plan C5).
    idempotency_argument: str | None = None

    @property
    def version(self) -> str:
        return tool_version(self.name, self.description, self.input_schema)

    def closed_schema(self) -> dict[str, Any]:
        """The schema the executor checks arguments against: no argument outside the pin.

        >>> PinnedTool("t", "d", {"type": "object", "properties": {}}).closed_schema()
        {'type': 'object', 'properties': {}, 'additionalProperties': False}
        """
        return {**dict(self.input_schema), "additionalProperties": False}


@dataclass(frozen=True, slots=True)
class ServerApproval:
    """One MCP server approved for one tenant, with the tools pinned for it."""

    tenant: str
    server: str
    #: the server's Streamable HTTP address
    url: str
    #: where the tenant's token for the server is kept; never the token itself
    secret_ref: str | None = None
    tools: tuple[PinnedTool, ...] = ()

    def tool(self, name: str) -> PinnedTool | None:
        """The pinned tool by its server-side name. ("create_task") -> pin ; ("drop") -> None"""
        return next((tool for tool in self.tools if tool.name == name), None)


class McpCatalog(Protocol):
    """Which MCP servers and tools a tenant has approved, read fresh at every check."""

    async def approved_servers(self, tenant: str) -> tuple[ServerApproval, ...]:
        """The tenant's approved servers with their pins. ("acme") -> (tasks,) ; else ()"""

    async def approved_server(self, tenant: str, server: str) -> ServerApproval | None:
        """One approved server of the tenant. ("acme", "tasks") -> approval ; revoked -> None"""


class InMemoryMcpCatalog:
    """`McpCatalog` in a dict, for tests and for a process with fixed approvals."""

    def __init__(self, approvals: tuple[ServerApproval, ...] = ()) -> None:
        self._approvals: dict[tuple[str, str], ServerApproval] = {}
        for approval in approvals:
            self.approve(approval)

    def approve(self, approval: ServerApproval) -> None:
        self._approvals[(approval.tenant, approval.server)] = approval

    def revoke(self, tenant: str, server: str) -> None:
        self._approvals.pop((tenant, server), None)

    async def approved_servers(self, tenant: str) -> tuple[ServerApproval, ...]:
        return tuple(a for (t, _), a in sorted(self._approvals.items()) if t == tenant)

    async def approved_server(self, tenant: str, server: str) -> ServerApproval | None:
        return self._approvals.get((tenant, server))


def pin_problems(tool: LiveTool, effect: str, idempotency_argument: str | None = None
                 ) -> list[str]:
    """Why a listed tool cannot be pinned as it is; empty when it can.

    >>> schema = {"type": "object", "properties": {"title": {"type": "string"}},
    ...           "required": ["title"]}
    >>> pin_problems(LiveTool("create_task", "Open a task", schema), "write")
    []
    >>> for problem in pin_problems(LiveTool("create_task", "", {"type": "object", "properties": {
    ...         "when": {"type": "string", "format": "date"}}}), "remove"):
    ...     print(problem)
    effect must be read or write
    the description is empty
    when uses format, which the executor cannot check
    """
    problems: list[str] = []
    if effect not in ("read", "write"):
        problems.append("effect must be read or write")
    if not TOOL_NAME.match(tool.name):
        problems.append(f"the name {tool.name!r} must match {TOOL_NAME.pattern}")
    if not tool.description.strip():
        problems.append("the description is empty")
    elif len(tool.description) > MAX_DESCRIPTION:
        problems.append(f"the description is longer than {MAX_DESCRIPTION} characters")
    schema = tool.input_schema
    if schema.get("type") != "object" or not isinstance(schema.get("properties", {}), Mapping):
        return problems + ["the input schema must be an object with named properties"]
    for name, rule in (schema.get("properties") or {}).items():
        problems += _rule_problems(str(name), rule)
    if idempotency_argument is not None:
        rule = (schema.get("properties") or {}).get(idempotency_argument) or {}
        if rule.get("type") != "string" or idempotency_argument not in (schema.get("required")
                                                                        or ()):
            problems.append(f"{idempotency_argument} must be a required text argument to carry "
                            "the idempotency key")
    return problems


def _rule_problems(name: str, rule: Any) -> list[str]:
    """Why one argument's rule cannot be fully checked by the executor; empty when it can.

    ("title", {"type": "string"}) -> [] ; ("meta", {"type": "object"}) -> one problem, because
    an object's inside would reach the server unchecked
    """
    if not isinstance(rule, Mapping):
        return [f"{name} has no rule"]
    unknown = sorted(set(rule) - KNOWN_KEYWORDS - {"title", "default"})
    if unknown:
        return [f"{name} uses {', '.join(unknown)}, which the executor cannot check"]
    if rule.get("type") == "object":
        return [f"{name} is an object, whose inside the executor cannot check"]
    if rule.get("type") == "array":
        return _rule_problems(f"{name}[]", rule.get("items") or {"type": None})
    if rule.get("type") not in ("string", "integer", "number", "boolean"):
        return [f"{name} has no single simple type"]
    return []


def pin_tool(tool: LiveTool, effect: Effect, idempotency_argument: str | None = None
             ) -> PinnedTool:
    """The pin of a listed tool, as a person approves it; ValueError when it cannot be pinned.

    >>> pin_tool(LiveTool("list_tasks", "List open tasks", {"type": "object", "properties": {}}),
    ...          "read").effect
    'read'
    """
    problems = pin_problems(tool, effect, idempotency_argument)
    if problems:
        raise ValueError(f"{tool.name} cannot be pinned: " + "; ".join(problems))
    return PinnedTool(name=tool.name, description=tool.description,
                      input_schema=dict(tool.input_schema), effect=effect,
                      idempotency_argument=idempotency_argument)
