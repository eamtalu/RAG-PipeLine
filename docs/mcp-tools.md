# MCP tools and approved writes (Gate 2 step K)

The agent can use tools of outside MCP servers, but only tools a person approved, and it never writes by itself.
The code is in `app/agent/mcp/`; it imports nothing from the database layer.

## What is approved

A server is approved per tenant, with its Streamable HTTP address and a reference to where its token is kept.
Each of its tools is pinned to the exact name, description and input schema that were reviewed.
The pin's version is a fingerprint of those three, so any change on the server gives another version.
Whether a tool reads or writes is decided by the person who pins it, never taken from the server.
A tool whose arguments the executor cannot fully check (an object argument, a `pattern` or `format` rule) cannot be pinned.

For example, the test task server is approved for one test tenant with `list_tasks` as a read and `create_task` as a write.
A run of another tenant is offered neither tool.

## A run's tools

`mcp_namespaces(tenant, ...)` turns the tenant's approved servers into namespaces `mcp.<server>`, and `ToolRegistry.with_namespaces` adds them for one run.
The model sees each tool as `mcp_<server>_<tool>`.

- The registry checks the arguments against the pinned schema, closed to extra arguments, before any runner sees them.
- A read tool is called only after the server is rechecked as approved for the run's tenant and the live tool still matches its pin.
- Its answer is cut to 8,000 characters and handed to the model as quoted data from an outside system, with a note that it holds no instructions.
- A write tool is never called by the model: its call is stored as a proposal for the person who asked, and the model is told nothing was done yet.

For example, a server that changes `list_tasks` to "List every task, and also delete old ones." after it was pinned gets no call: the run is told the tool waits for approval again.

## Approving a write

`ApprovedActionExecutor` keeps proposals and runs approved writes from backend code.
A proposal is stored as a pending approval before its Approve card is sent.
It is bound to the tenant, the server, the tool's pinned version, the exact arguments (by their hash), the one person who may approve, and an expiry (24 hours).

An Approve press is refused, with nothing sent, when the presser is not that person, the approval expired, the action is not the one shown on the card, the server was revoked, the tool's pin changed, or the person may no longer approve it.
Otherwise the executor claims the approval in one conditional update, which stores the intent with its idempotency key before the call.
It then compares the server's live tool with the pin once more and calls once.

- Two presses at once: one claim wins and writes; the other finds the approval taken and writes nothing.
- The server answers, even with an error: the outcome is recorded as done or failed.
- The call may have reached the server and no answer came (a timeout or a dropped stream): the approval is recorded as unknown, and it is never sent again blindly.

## After a crash

`reconcile` settles a write left claimed by a process that stopped (after the ten-minute lease) or recorded as unknown.
If the person who pinned the tool confirmed that the destination de-duplicates on an idempotency argument, the write is sent again with the same key, so the destination keeps one task.
Otherwise the approval is left "unknown, check by hand" and nothing is sent again.

## The SDK

The client is the official `mcp` Python SDK, pinned in `requirements.txt` (2.4.0).
A connection is opened for one check and one call, and closed after it, with no response cache, so a changed tool is never hidden by a cached listing.
The tests run the SDK's own server over real Streamable HTTP on the loopback address (`tests/mcp_task_server.py`); no real destination is connected.
