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
#: the keywords an input schema may use at its top; any other constraint (anyOf,
#: minProperties, ...) is one the executor could not enforce, so such a tool is not pinned
ROOT_KEYWORDS = frozenset({"type", "properties", "required", "additionalProperties", "title",
                           "description"})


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
    #: the argument the executor puts each write's idempotency key in; None = no key is sent
    idempotency_argument: str | None = None
    #: the person who pinned the tool confirmed the destination keeps one write per key: a
    #: write whose outcome is unclear may then be sent again with the same key (plan C5)
    is_deduplicating: bool = False
    #: a read tool of the same server that tells, from the key alone, whether the write
    #: exists ({"exists": true|false}); a write whose outcome is unclear is checked with it
    lookup_tool: str | None = None
    #: the argument that names the site a call is about, as the person who pinned it said;
    #: None = the tool is not about one site, so only a person who sees every site may use it
    site_argument: str | None = None
    #: the argument that names the company a call is about; a run limited to one company
    #: may use only a tool that names it, so the company boundary is enforced, not assumed
    company_argument: str | None = None
    #: for a read about one site or company: the field of each returned record that holds its
    #: site and its company, so a record outside the request is withheld, never shown
    result_site_field: str | None = None
    result_company_field: str | None = None
    #: for a read about one site or company: the only record fields the model may see, each a
    #: plain value; anything else of a record, nested data above all, is never passed on
    result_fields: tuple[str, ...] = ()
    #: the person who pinned the tool confirmed it handles no company's data (a task list, a
    #: ticket desk), so a run of one company may use it without a company argument; False
    #: = it may touch company data, so such a run needs the company argument
    is_company_neutral: bool = False

    @property
    def version(self) -> str:
        return tool_version(self.name, self.description, self.input_schema)

    def closed_schema(self) -> dict[str, Any]:
        """The schema the executor checks arguments against: no argument outside the pin.

        >>> PinnedTool("t", "d", {"type": "object", "properties": {}}).closed_schema()
        {'type': 'object', 'properties': {}, 'additionalProperties': False}
        """
        return {**dict(self.input_schema), "additionalProperties": False}

    def proposal_schema(self) -> dict[str, Any]:
        """The closed schema without the idempotency key, which only the executor sets.

        >>> schema = PinnedTool("t", "d", {"type": "object", "properties": {"title": {}, "key": {}},
        ...                     "required": ["title", "key"]}, "write", "key").proposal_schema()
        >>> schema["properties"], schema["required"], schema["additionalProperties"]
        ({'title': {}}, ['title'], False)
        """
        schema = self.closed_schema()
        if not self.idempotency_argument:
            return schema
        properties = {k: v for k, v in (schema.get("properties") or {}).items()
                      if k != self.idempotency_argument}
        required = [k for k in schema.get("required") or () if k != self.idempotency_argument]
        return {**schema, "properties": properties, "required": required}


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
    #: the account or project on the server that writes land in, as the approver named it
    #: ("warehouse-team project"); a token for another account needs a new approval with it
    account: str = ""

    def tool(self, name: str) -> PinnedTool | None:
        """The pinned tool by its server-side name. ("create_task") -> pin ; ("drop") -> None"""
        return next((tool for tool in self.tools if tool.name == name), None)

    @property
    def destination(self) -> str:
        """The fingerprint of where writes go: the address, the account and its token reference.

        >>> a = ServerApproval("acme", "tasks", "https://a/mcp", "s1", account="team")
        >>> a.destination == ServerApproval("acme", "tasks", "https://b/mcp", "s1",
        ...                                 account="team").destination
        False
        >>> a.destination == ServerApproval("acme", "tasks", "https://a/mcp", "s1",
        ...                                 account="other").destination
        False
        """
        text = json.dumps({"url": self.url, "secret_ref": self.secret_ref,
                           "account": self.account}, sort_keys=True)
        return hashlib.sha256(text.encode()).hexdigest()

    def recovery_policy(self, pin: PinnedTool) -> dict[str, Any]:
        """The pin's approved policy as plain values: how an unclear write is settled (with
        the lookup tool's version) and which argument names its site; bound to each approval,
        so any change refuses it.

        >>> ServerApproval("acme", "tasks", "u").recovery_policy(
        ...     PinnedTool("t", "d", {}, "write", "key", True))["dedup"]
        True
        """
        lookup = self.tool(pin.lookup_tool) if pin.lookup_tool else None
        return {"key": pin.idempotency_argument, "dedup": pin.is_deduplicating,
                "lookup": pin.lookup_tool, "lookup_version": lookup.version if lookup else None,
                "site": pin.site_argument, "company": pin.company_argument,
                "company_neutral": pin.is_company_neutral}

    def without_invalid_pins(self) -> ServerApproval:
        """This approval without the pins its problems name, so a misconfigured row is never
        used: a write whose lookup is not a pinned read is not offered or run at all.

        (create_task looking up with a write tool) -> the approval without create_task
        """
        broken = {problem.split(" ", 1)[0] for problem in self.problems()}
        if not broken:
            return self
        return ServerApproval(tenant=self.tenant, server=self.server, url=self.url,
                              secret_ref=self.secret_ref, account=self.account,
                              tools=tuple(t for t in self.tools if t.name not in broken))

    def problems(self) -> list[str]:
        """Why this approval is not consistent; empty when it is.

        (create_task looking up with find_task, a pinned read) -> [] ;
        (lookup_tool naming a write, or a tool not pinned) -> one problem
        """
        problems = []
        for pin in self.tools:
            for kind, argument, field_ in (("site", pin.site_argument, pin.result_site_field),
                                           ("company", pin.company_argument,
                                            pin.result_company_field)):
                if argument is None:
                    continue
                rule = (pin.input_schema.get("properties") or {}).get(argument) or {}
                if rule.get("type") != "string" or argument not in (
                        pin.input_schema.get("required") or ()):
                    problems.append(f"{pin.name} names its {kind} in {argument}, which must be "
                                    "a required text argument")
                if pin.effect == "read" and not field_:
                    problems.append(f"{pin.name} reads one {kind} but names no field of the "
                                    f"records that holds the {kind}")
                elif pin.effect == "read" and field_ not in pin.result_fields:
                    problems.append(f"{pin.name} must pass on {field_}, the field that holds "
                                    f"the {kind}, among its result fields")
            if pin.is_company_neutral and pin.company_argument:
                problems.append(f"{pin.name} names a company argument but is marked as "
                                "handling no company's data")
            if pin.lookup_tool is None:
                continue
            lookup = self.tool(pin.lookup_tool)
            if lookup is None or lookup.effect != "read":
                problems.append(f"{pin.name} looks up with {pin.lookup_tool}, which is not a "
                                "pinned read tool")
            elif pin.idempotency_argument not in (lookup.input_schema.get("required") or ()):
                problems.append(f"{pin.name} looks up with {pin.lookup_tool}, which must take "
                                f"{pin.idempotency_argument}")
        return problems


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
        problems = approval.problems()
        if problems:
            raise ValueError("; ".join(problems))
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
    unknown_root = sorted(set(schema) - ROOT_KEYWORDS)
    if unknown_root:
        problems.append(f"the schema uses {', '.join(unknown_root)}, which the executor "
                        "cannot check")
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


def pin_tool(tool: LiveTool, effect: Effect, idempotency_argument: str | None = None, *,
             is_deduplicating: bool = False, lookup_tool: str | None = None,
             site_argument: str | None = None, company_argument: str | None = None,
             result_site_field: str | None = None,
             result_company_field: str | None = None, result_fields: tuple[str, ...] = (),
             is_company_neutral: bool = False) -> PinnedTool:
    """The pin of a listed tool, as a person approves it; ValueError when it cannot be pinned.

    >>> pin_tool(LiveTool("list_tasks", "List open tasks", {"type": "object", "properties": {}}),
    ...          "read").effect
    'read'
    """
    problems = pin_problems(tool, effect, idempotency_argument)
    if (is_deduplicating or lookup_tool) and idempotency_argument is None:
        problems.append("de-duplication and a lookup need the argument that carries the key")
    if (is_deduplicating or lookup_tool) and effect != "write":
        problems.append("only a write is de-duplicated or looked up")
    if problems:
        raise ValueError(f"{tool.name} cannot be pinned: " + "; ".join(problems))
    return PinnedTool(name=tool.name, description=tool.description,
                      input_schema=dict(tool.input_schema), effect=effect,
                      idempotency_argument=idempotency_argument,
                      is_deduplicating=is_deduplicating, lookup_tool=lookup_tool,
                      site_argument=site_argument, company_argument=company_argument,
                      result_site_field=result_site_field,
                      result_company_field=result_company_field,
                      result_fields=tuple(result_fields),
                      is_company_neutral=is_company_neutral)
