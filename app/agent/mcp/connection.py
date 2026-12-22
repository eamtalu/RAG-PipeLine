"""The port to a live MCP server, and its adapter over the official `mcp` SDK.

A connection is opened for one piece of work (a check and a call) and closed after it, so no
process holds a connection per tenant while it waits. The adapter tells these endings apart,
because a write's safety depends on it (plan C5):
    the tool ran and answered                    -> ToolCallResult; is_error when the tool
                                                    reported an error, which does not prove
                                                    that nothing was written
    the protocol refused the call before any tool ran (bad arguments, no such tool)
                                                 -> ToolCallResult(is_rejected=True): not done
    the call was never sent (no connection)      -> McpUnavailable, safe to say "not done"
    the call may have reached the server, no answer (timeout, dropped stream)
                                                 -> McpOutcomeUnknown, never resent blindly
"""

from __future__ import annotations

import logging
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Awaitable, Callable, Mapping, Protocol

from app.agent.mcp.pins import LiveTool, ServerApproval

logger = logging.getLogger(__name__)

#: the most tools one listing is read for; a server listing more is refused, not cut short
MAX_LISTED_TOOLS = 200
#: the most pages one listing follows
MAX_LIST_PAGES = 10

#: JSON-RPC errors a server returns before running any tool: the call was not carried out
REJECTED_BEFORE_RUNNING = frozenset({-32700, -32600, -32601, -32602})

#: Gives the token for a server from its secret reference: (tenant, server, secret_ref) ->
#: token, or None unless the secret is the tenant's MCP token for exactly this server.
SecretLookup = Callable[[str, str, str], Awaitable["str | None"]]


class McpUnavailable(Exception):
    """The server could not be reached, so nothing was sent to it."""


class McpOutcomeUnknown(Exception):
    """A call may have reached the server and no answer came back: it may or may not have run."""


@dataclass(frozen=True, slots=True)
class ToolCallResult:
    """What a server answered to one call."""

    #: the tool ran and reported an error; it may still have written something
    is_error: bool
    #: the text blocks of the answer, joined
    text: str
    #: the answer's structured value, when the tool returns one
    structured: Mapping[str, Any] | None = field(default=None, hash=False)
    #: the protocol refused the call before any tool ran, so nothing was done
    is_rejected: bool = False


class McpConnection(Protocol):
    """One open connection to one server."""

    async def list_tools(self) -> tuple[LiveTool, ...]:
        """The tools the server lists now. () -> (create_task, list_tasks) ; >200 -> error"""

    async def call_tool(self, name: str, arguments: Mapping[str, Any]) -> ToolCallResult:
        """Call one tool. ("create_task", {...}) -> result ; dropped -> McpOutcomeUnknown"""


class McpConnector(Protocol):
    """Opens a connection to an approved server for one piece of work."""

    def connect(self, approval: ServerApproval) -> Any:
        """An async context manager giving an `McpConnection`; McpUnavailable when unreachable."""


class SdkMcpConnector:
    """`McpConnector` over the official `mcp` SDK's Streamable HTTP client."""

    def __init__(self, *, secret_for: SecretLookup | None = None,
                 timeout_seconds: float = 20.0) -> None:
        self._secret_for = secret_for
        self._timeout_seconds = timeout_seconds

    @asynccontextmanager
    async def connect(self, approval: ServerApproval) -> AsyncIterator[McpConnection]:
        """A connection to the approved server's address, closed when the work is done.

        (approval for http://127.0.0.1:8123/mcp) -> a connection ; (nothing listening) ->
        McpUnavailable, nothing sent
        """
        # Imported here so that the agent package loads without the SDK where no MCP server
        # is configured; a process that connects has it installed (requirements.txt).
        from mcp import Client
        from mcp.client.oauth import BearerAuth

        # Step 1: Read the tenant's token by its reference only now, so that a token is held
        # for one connection and never stored with the approval.
        auth = None
        if approval.secret_ref:
            # a server approved with a token is never reached without it
            token = (await self._secret_for(approval.tenant, approval.server,
                                            approval.secret_ref)
                     if self._secret_for is not None else None)
            if not token:
                raise McpUnavailable(f"no token is stored for {approval.server}")
            auth = BearerAuth(token)
        # Step 2: Open the connection with no response cache, because a cached tool listing
        # would hide a changed tool from the version check.
        stack = AsyncExitStack()
        try:
            client = await stack.enter_async_context(Client(
                approval.url, cache=None, read_timeout_seconds=self._timeout_seconds,
                keep_open_on_network_error=True, auth=auth))
        except Exception as exc:  # noqa: BLE001 - every failure to connect means "not sent"
            await _close_quietly(stack, approval.server)
            raise McpUnavailable(f"{approval.server} could not be reached") from exc
        try:
            yield _SdkConnection(client, approval.server)
        finally:
            await _close_quietly(stack, approval.server)


async def _close_quietly(stack: AsyncExitStack, server: str) -> None:
    """Close the connection; a failure to close never changes the outcome already known."""
    try:
        await stack.aclose()
    except Exception as exc:  # noqa: BLE001 - logged; the call's own outcome stands
        logger.warning("mcp.close_failed server=%s error=%s", server, type(exc).__name__)


class _SdkConnection:
    """`McpConnection` over an open SDK client."""

    def __init__(self, client: Any, server: str) -> None:
        self._client = client
        self._server = server

    async def list_tools(self) -> tuple[LiveTool, ...]:
        tools: list[LiveTool] = []
        cursor: str | None = None
        for _ in range(MAX_LIST_PAGES):
            try:
                page = await self._client.list_tools(cursor=cursor)
            except Exception as exc:  # noqa: BLE001 - a listing changes nothing on the server
                raise McpUnavailable(f"{self._server} did not list its tools") from exc
            tools += [LiveTool(name=t.name, description=t.description or "",
                               input_schema=dict(t.input_schema or {})) for t in page.tools]
            if len(tools) > MAX_LISTED_TOOLS:
                raise McpUnavailable(f"{self._server} lists more than {MAX_LISTED_TOOLS} tools")
            cursor = page.next_cursor
            if not cursor:
                return tuple(tools)
        raise McpUnavailable(f"{self._server} lists its tools over more than "
                             f"{MAX_LIST_PAGES} pages")

    async def call_tool(self, name: str, arguments: Mapping[str, Any]) -> ToolCallResult:
        from mcp.shared.exceptions import ConnectionClosedError, MCPError, RequestTimeoutError

        try:
            # the session's single request: the high-level client may re-list a changed tool
            # and send again by itself, and every resend is the executor's decision alone
            result = await self._client.session.call_tool(name, dict(arguments))
        except (RequestTimeoutError, ConnectionClosedError) as exc:
            # the SDK says of both: the peer may still have acted on the request
            raise McpOutcomeUnknown(f"{name} on {self._server}: no answer") from exc
        except MCPError as exc:
            if exc.code in REJECTED_BEFORE_RUNNING:
                # parse, request, method or argument errors come before any tool runs
                return ToolCallResult(is_error=True, text=exc.message, is_rejected=True)
            # any other error response may come after the tool did something
            raise McpOutcomeUnknown(f"{name} on {self._server}: error {exc.code}") from exc
        except Exception as exc:  # noqa: BLE001 - anything else after sending is unclear too
            raise McpOutcomeUnknown(f"{name} on {self._server}: {type(exc).__name__}") from exc
        text = "\n".join(block.text for block in result.content
                         if getattr(block, "type", None) == "text")
        return ToolCallResult(is_error=bool(result.is_error), text=text,
                              structured=result.structured_content)
