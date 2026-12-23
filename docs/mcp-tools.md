# MCP tools and approved writes (Gate 2 step K)

The agent can use tools of outside MCP servers, but only tools a person approved, and it never writes by itself.
The code is in `app/agent/mcp/`; it imports nothing from the database layer.

## What is approved

A server is approved per tenant, with its Streamable HTTP address, the account or project on it that writes land in, and a reference to where its token is kept.
A server approved with a token is never reached without it, and only the tenant's `mcp_token` secret owned by `mcp_server:<name>` is revealed for it, read with every condition at once, never another integration's secret.
A token replaced under the same reference for another account cannot be detected without the server reporting its identity, so moving to another account is done as a new approval with its new account.
Each of its tools is pinned to the exact name, description and input schema that were reviewed.
The pin's version is a fingerprint of those three, so any change on the server gives another version.
Whether a tool reads or writes is decided by the person who pins it, never taken from the server.
A tool whose arguments the executor cannot fully check (an object argument, a `pattern` or `format` rule, or a top-level rule such as `anyOf`) cannot be pinned.

A write's pin also records how an unclear write may be settled (its recovery policy):

- the argument the executor puts each write's idempotency key in, if any;
- whether the person confirmed the destination keeps one write per key (de-duplicating);
- a pinned read tool of the same server that tells, from the key alone, whether the write exists (a lookup), bound with its own version.

Each pin may also name the argument that says which site a call is about (`site_argument`).
A tool pinned without one is not about one site, so only a person who sees every site may use it; the site is never guessed from argument names.
An approval whose pins are not consistent (a lookup that is not a pinned read, a site argument the schema does not require) is refused before it is saved (`save_server`), and a pin a stored row set makes inconsistent is not used.

For example, the test task server is approved for one test tenant with `list_tasks` as a read and `create_task` as a write.
A run of another tenant is offered neither tool.

## A run's tools

`mcp_namespaces(tenant, ...)` turns the tenant's approved servers into namespaces `mcp.<server>`, and `ToolRegistry.with_namespaces` adds them for one run.
The model sees each tool as `mcp_<server>_<tool>`.

- The registry checks the arguments against the pinned schema, closed to extra arguments, before any runner sees them.
- Every call is held to the run's own scope, its sites and its company, which the host derives from the run's trusted data scope (`run_scope`), never from the arguments: a Brighton-only workflow of a person who also sees London never reaches London, a tool about no one site needs a run of every site, and a run limited to company 701 may use only a tool that names its company in a declared argument, for 701 only, unless the person who pinned the tool confirmed it handles no company's data (`is_company_neutral`, such as a task desk).
- The host checks every call against both the scope the run was limited to and the tenant's current policy: a company the run selected must still be enabled (a space may enable several), a run with no company follows the space's own scope today, and the person's record decides at the call's site today, so a company disabled or a site removed since the proposal blocks the write.
- A read about one site or company must answer with records whose declared fields (`result_site_field`, `result_company_field`) hold exactly what was asked; only the pinned plain fields of those records (`result_fields`) reach the model, never the rest of the answer or any nested data, and an answer with any other record, or with no records to check, is withheld with a fixed message that repeats nothing from it.
- A read tool is offered only when the host gives a reader check, and called only after the server is rechecked as approved for the run's tenant at the same destination, the person may read at the call's declared site within the run's sites (`ask`), and the live tool still matches its pin; the approval and the access are checked again right before the call, after the tools were listed.
- Its answer is cut to 8,000 characters and handed to the model as quoted data from an outside system, with a note that it holds no instructions.
- A write tool is never called by the model: its call is stored as a proposal for the person who asked, and the model is told nothing was done yet.

For example, a server that changes `list_tasks` to "List every task, and also delete old ones." after it was pinned gets no call: the run is told the tool waits for approval again.

## Approving a write

`ApprovedActionExecutor` keeps proposals and runs approved writes from backend code.
A proposal is stored as a pending approval before its Approve card is sent.
Its arguments are checked against the pinned schema there too, because a workflow step proposes without the registry.
It is bound, by one hash, to the tenant, the server and its destination (address, account and token reference), the tool's pinned version and recovery policy, and the exact arguments; it is also bound to the one person who may approve and an expiry (24 hours).
The run's scope (its sites and company) is part of that hash, so approval and recovery never go beyond it; a run limited to no site cannot propose.
Its id is the operation's own: the proposing run, step, server, tool and arguments, whatever the scope or policy.
A resumed step that proposes the same operation again finds the same approval: while it is pending, the newer proposal replaces it (the old card then no longer matches); once it was claimed or ended, it keeps its one write, so a narrower scope can never make a second one.
Every proposal and every replacement gets its own revision, which the card carries; a claim and a refusal are conditional on that exact revision and approver, so an old card pressed after a replacement neither claims nor spoils the new proposal, even when the contents changed back to what the old card showed.
The idempotency key comes from that id alone.

An Approve press is refused, with nothing sent, when the presser is not that person, the approval expired, the action is not the one shown on the card, the server was revoked or moved to another address or account, the tool's pin or recovery policy changed, or the person may no longer have this exact action carried out.
The host answers that last check from the person's current access record: they need `run_actions` at the site named by the pin's site argument, or at every site when the pin names none, and that site must be within the run's sites bound to the approval.
The expiry is checked again once the access check returns, and the claim is renewed only while unexpired, so neither a slow check nor a renewal waiting on a lock can carry a write past it.
Otherwise the executor claims the approval in one conditional update, which stores the intent with its idempotency key before the call.
It then compares the server's live tool with the pin, runs the same checks once more, checks the exact outbound arguments (key included) against the pinned schema, renews its claim, and calls once.
A process paused past its lease whose write was taken over by another finds its claim gone and sends nothing.
The call is the SDK session's single request: the SDK's high-level client can re-list a changed tool and send again by itself, and every resend is the executor's decision alone.

- Two presses at once: one claim wins and writes; the other finds the approval taken and writes nothing.
- The tool answers: done.
- The protocol refuses the call before any tool runs (bad arguments, no such tool): failed, nothing was written.
- The tool reports an error, or the call may have reached the server and no answer came (a timeout or a dropped stream): unknown, because the destination may have saved the task before it failed; it is never sent again blindly.

## After a crash

`reconcile` settles a write left claimed by a process that stopped (after the ten-minute lease) or recorded as unknown.
It first runs every check of an Approve press again (expiry, the action, the destination, the pin and its policy, the person's access); if one fails, the write stays unknown and nothing is sent.

- With a lookup: the lookup's live tool, the whole gate and the lookup's exact request are checked, then the destination is read by the key; found means done; not found means sent again with the same key when the destination de-duplicates, and otherwise unknown, because the write may still be in flight; an unclear answer leaves it unknown.
- With de-duplication and no lookup: the write is sent again with the same key, so the destination keeps one task.
- With neither: the approval is left "unknown, check by hand" and nothing is sent again.

`sweep(tenant, store)` reconciles one batch of the writes that are due: claims past their lease, and unknown writes whose next check time has come.
An unknown write a sweep can settle later (with a lookup or de-duplication, after a lost answer or an unreachable server) gets a next check time; one only a person can settle gets none, so it never fills the batch and newer writes are never starved.
A scheduled write that has meanwhile become manual-only (it expired, or access was removed) is taken out of the schedule when it comes due.
A due write the sweep fails on is postponed by the lease and counted, whether the error came before the claim or after recovery took it (then the claim's owner records it); after five failures it is left for a person, with nothing sent and nothing claimed about its outcome.
An unknown write is taken over only when it has a check time and that time has come, in the same conditional update, so a second sweeper can never skip the retry delay or take back a write just left for a person, and one write that fails to settle never stops the rest of the batch.
Reopening a write left for a person is a separate, deliberate step, not part of step K.
Tools that address warehouses (company and warehouse pairs) stay out of scope until their pins declare the warehouse argument and the host checks it against the allowed pairs.

## The SDK

The client is the official `mcp` Python SDK, pinned in `requirements.txt` (2.4.0).
A connection is opened for one check and one call, and closed after it, with no response cache, so a changed tool is never hidden by a cached listing.
The tests run the SDK's own server over real Streamable HTTP on the loopback address (`tests/mcp_task_server.py`); no real destination is connected.
