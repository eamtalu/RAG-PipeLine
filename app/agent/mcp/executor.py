"""The backend executor of approved MCP writes: each runs at most once, from code, never a model.

`propose` stores a proposal as a pending approval, after checking the tool is a pinned write of
a server the tenant still approves and the arguments fit its pinned schema; the Approve card is
sent only after that (plan C5). The same run, step and action always give the same approval.

`approve` is what an Approve press calls. The presser must be the one person bound to the
approval, and it must still be pending. Then the gate checks, before the claim and again right
before the call:
    it has not expired                                       -> else expired
    the stored action still hashes to the approved one       -> else action_changed
    the server is still approved, at the same address,
    account and token reference                              -> else server_revoked /
                                                                destination_changed
    the tool is still a pinned write with the same version
    and the same recovery policy (lookup version included)   -> else tool_not_approved /
                                                                tool_changed / policy_changed
    the person may still approve this exact action           -> else access_removed
    and it still has not expired once that check returned    -> else expired
Between the two checks the executor claims the approval atomically (the stored intent with its
idempotency key) and compares the server's live tool with the pin; the exact outbound
arguments, key included, are checked against the pinned schema; the claim is renewed, so a
process that was taken over never sends; then it calls once, with a single request the SDK
does not repeat by itself.

`reconcile` settles a write whose outcome is unclear (a claim whose process stopped, or an
unknown outcome). The gate is checked first: if it fails, the write stays unknown. Then:
    the pin names a lookup tool       -> read the destination by the key, after the gate again
                                         and a check of the lookup's own pin and arguments:
                                         found -> done ; not found -> sent again only if
                                         de-duplicating, else unknown, because the write may
                                         still be in flight ; unclear -> unknown
    the destination de-duplicates     -> sent again with the same key
    neither                           -> unknown, check by hand; nothing is sent again
"""

from __future__ import annotations

import json
import logging
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable, Mapping

from app.agent.capabilities.arguments import checked_arguments
from app.agent.mcp.approvals import (
    CLAIMED, DEFAULT_APPROVAL_TTL, DONE, EXPIRED, FAILED, PENDING, REFUSED, UNKNOWN, Approval,
    ApprovalStore, DueApprovals, ProposedAction, idempotency_key)
from app.agent.mcp.connection import (
    McpConnection, McpConnector, McpOutcomeUnknown, McpUnavailable, ToolCallResult)
from app.agent.mcp.pins import McpCatalog, PinnedTool, ServerApproval

logger = logging.getLogger(__name__)

#: Whether the bound approver may still have this exact action carried out now:
#: (approval, server, pin) -> bool. The host answers from the person's current access and the
#: action's own arguments (such as its site), never from the approval's record of the past.
ApproverAccess = Callable[[Approval, ServerApproval, PinnedTool], Awaitable[bool]]

#: how long a claimed write may go without an answer before `reconcile` may take it over
DEFAULT_CLAIM_LEASE = timedelta(minutes=10)
#: the most characters of a destination's answer kept on the approval
MAX_OUTCOME_TEXT = 2000
#: how often a sweep may fail to look at one write before it is left for a person
MAX_SWEEP_FAILURES = 5
#: unknown endings a later sweep may settle, given a lookup or de-duplication: the
#: destination or the network may answer next time. Any other reason (access removed, a
#: changed pin or destination) waits for a person.
RETRYABLE_REASONS = frozenset({"no_answer", "destination_error", "server_unreachable",
                               "lookup_unreachable", "lookup_unclear", "lookup_not_found"})


def has_recovery(policy: Mapping[str, Any]) -> bool:
    """Whether an approval's bound policy gives a sweep any way to settle an unclear write.

    >>> has_recovery({"key": "k", "dedup": True, "lookup": None})
    True
    >>> has_recovery({"key": "k", "dedup": False, "lookup": "find_task"})
    True
    >>> has_recovery({"key": None, "dedup": False, "lookup": None})
    False
    """
    return bool(policy.get("dedup")) or bool(policy.get("lookup"))


class ProposalRefused(Exception):
    """A proposal that cannot be stored: not an approved write, or arguments that do not fit."""


@dataclass(frozen=True, slots=True)
class ExecutionResult:
    """What an Approve press or a reconcile ended in, for the card and the log.

    status: done | failed | unknown | refused | expired | already_handled | not_found
    """

    status: str
    reason: str | None = None
    approval: Approval | None = None


@dataclass(frozen=True, slots=True)
class _Cleared:
    """What the gate found current: the server and the pin a write may use."""

    server: ServerApproval
    pin: PinnedTool


def _now() -> datetime:
    return datetime.now(timezone.utc)


class ApprovedActionExecutor:
    """Stores proposals and runs approved MCP writes once."""

    def __init__(self, *, store: ApprovalStore, catalog: McpCatalog, connector: McpConnector,
                 may_approve: ApproverAccess, clock: Callable[[], datetime] = _now,
                 lease: timedelta = DEFAULT_CLAIM_LEASE,
                 new_token: Callable[[], str] = lambda: uuid.uuid4().hex) -> None:
        self._store = store
        self._catalog = catalog
        self._connector = connector
        self._may_approve = may_approve
        self._clock = clock
        self._lease = lease
        self._new_token = new_token

    async def propose(self, action: ProposedAction, *,
                      ttl: timedelta = DEFAULT_APPROVAL_TTL) -> Approval:
        """The stored approval of a proposal; ProposalRefused when it cannot be one.

        (create_task, pinned write of an approved server) -> Approval(pending) ;
        (the same run and step proposing it again) -> that same approval ;
        (a read tool, a revoked server, a changed pin, arguments that do not fit) -> refused
        """
        # Step 1: Recheck the pin now, because the server may have been revoked or the tool
        # changed since the model was offered it; a proposal for it could never be approved.
        server = await self._catalog.approved_server(action.tenant, action.server)
        pin = server.tool(action.tool) if server is not None else None
        if pin is None or pin.effect != "write":
            raise ProposalRefused("it is not an approved write")
        if (pin.version, server.recovery_policy(pin), server.destination) != (
                action.tool_version, dict(action.recovery_policy), action.destination):
            raise ProposalRefused("the tool or its server changed")
        if not (action.run_scope or {}).get("sites"):
            raise ProposalRefused("the run is limited to no site")
        # Step 2: Check the arguments against the pinned schema here too, because a workflow
        # proposes without the registry's check; the key is the executor's to set.
        clean, problems = checked_arguments(pin.proposal_schema(), action.arguments)
        if problems or clean != dict(action.arguments):
            raise ProposalRefused("the arguments do not fit: " + "; ".join(problems or
                                                                         ["they were changed"]))
        # Step 3: Store it pending before any card is sent, once per operation (run, step,
        # tool and arguments), so an Approve press always finds the exact action and a resumed
        # step never makes a second write of the same operation.
        approval = Approval.of(action, now=self._clock(), ttl=ttl)
        was_new = await self._store.create(approval)
        existing = await self._store.get(action.tenant, approval.approval_id)
        # Step 4: The same operation proposed again with another binding (a narrower scope, a
        # new policy) replaces it only while nobody pressed Approve; once claimed or ended,
        # the operation keeps its one write and the old binding.
        if (not was_new and existing is not None and existing.status == PENDING
                and existing.payload_hash != approval.payload_hash):
            await self._store.replace_pending(approval, was_payload_hash=existing.payload_hash)
            existing = await self._store.get(action.tenant, approval.approval_id)
        logger.info("mcp.proposed tenant=%s approval=%s server=%s tool=%s new=%s",
                    action.tenant, approval.approval_id, action.server, action.tool, was_new)
        return existing

    async def approve(self, tenant: str, approval_id: str, *, approver: str,
                      seen_payload_hash: str) -> ExecutionResult:
        """Run the approved write once, or say why not.

        (Sam presses Approve on Sam's pending task) -> done, one task written ;
        (Sam presses again) -> already_handled, nothing written ; (expired) -> expired
        """
        approval = await self._store.get(tenant, approval_id)
        if approval is None:
            return ExecutionResult("not_found")
        # Step 1: Refuse anyone but the bound approver without touching the approval, so that
        # a press by the wrong person cannot spoil the right person's card.
        if approval.approver != approver:
            return ExecutionResult(REFUSED, "not_your_approval", approval)
        if approval.status != PENDING:
            return ExecutionResult("already_handled", approval.status, approval)
        # Step 2: Run the gate before the claim, so that a refused approval never shows as
        # attempted. A card for another revision of the action is refused without touching
        # the row, so a stale card can neither claim nor spoil the newer proposal.
        if seen_payload_hash != approval.payload_hash:
            return ExecutionResult(REFUSED, "action_changed", approval)
        cleared, reason = await self._gate(approval)
        if reason is not None:
            return await self._refused(approval, EXPIRED if reason == "expired" else REFUSED,
                                       reason)
        # Step 3: Claim exactly the revision and approver checked, in one conditional update
        # that stores the intent with its key, so two presses write once and a proposal
        # replaced in the meantime is never claimed by the old card.
        token = self._new_token()
        key = idempotency_key(tenant, approval_id)
        if not await self._store.try_claim(tenant, approval_id, claimed_by=token,
                                           idempotency_key=key, now=self._clock(),
                                           payload_hash=approval.payload_hash,
                                           approver=approver):
            latest = await self._store.get(tenant, approval_id)
            return ExecutionResult("already_handled", latest.status if latest else None, latest)
        claimed = await self._store.get(tenant, approval_id)
        return await self._send(claimed, cleared, token, is_first_send=True)

    async def reconcile(self, tenant: str, approval_id: str) -> ExecutionResult:
        """Settle a write whose outcome is unclear: look it up, resend by key, or leave it.

        (crashed after the call, destination de-duplicates by key) -> retried with the same
        key, done ; (a lookup finds the task) -> done ; (no guarantee, no lookup) -> unknown,
        nothing sent ; (done) -> already_handled
        """
        approval = await self._store.get(tenant, approval_id)
        if approval is None:
            return ExecutionResult("not_found")
        now = self._clock()
        is_stale = (approval.status == CLAIMED and approval.claimed_at is not None
                    and approval.claimed_at < now - self._lease)
        if not (is_stale or approval.status == UNKNOWN):
            return ExecutionResult("already_handled", approval.status, approval)
        # Step 1: Run the whole gate first, because a write sent again after access was
        # removed, the destination moved or the approval expired could be its first write.
        cleared, reason = await self._gate(approval)
        has_way = reason is None and (cleared.pin.lookup_tool or cleared.pin.is_deduplicating)
        # an unknown write already left for a person stays as it is; one still scheduled is
        # taken over below only to clear its schedule, so it can never fill a sweep's batch
        if not has_way and approval.status == UNKNOWN and approval.next_check_at is None:
            return ExecutionResult(UNKNOWN, reason or "no_idempotency_guarantee", approval)
        # Step 2: Take the write over once, and an unknown one only when its check is due, so
        # two sweeps never both act on it and a sweep never skips the retry delay.
        token = self._new_token()
        if not await self._store.try_reclaim(tenant, approval_id, claimed_by=token, now=now,
                                             stale_before=now - self._lease):
            latest = await self._store.get(tenant, approval_id)
            return ExecutionResult("already_handled", latest.status if latest else None, latest)
        # Step 3: Read the destination when a lookup is pinned, otherwise resend by the key
        # stored at the first claim, which the destination de-duplicates on. An error on the
        # way is recorded by this claim's owner, counted and backed off, so it can never come
        # back stale and fail the same way uncounted.
        try:
            claimed = await self._store.get(tenant, approval_id)
            if not has_way:
                return await self._finish(claimed, token, UNKNOWN, {
                    "reason": reason or "no_idempotency_guarantee", "sent_again": False})
            if cleared.pin.lookup_tool:
                return await self._looked_up(claimed, cleared, token)
            return await self._send(claimed, cleared, token, is_first_send=False)
        except Exception:
            now = self._clock()
            await self._store.release_failed(tenant, approval_id, claimed_by=token, now=now,
                                             retry_at=now + self._lease,
                                             max_failures=MAX_SWEEP_FAILURES)
            raise

    async def sweep(self, tenant: str, due: DueApprovals) -> list[ExecutionResult]:
        """Reconcile every write of the tenant that is due now, one batch.

        (one stale claim with a de-duplicating destination, one manual-only unknown) ->
        [the claim settled] ; the manual one is not in the batch
        """
        now = self._clock()
        ids = await due.due(tenant, now=now, stale_before=now - self._lease)
        results = []
        for approval_id in ids:
            # one write that fails to settle (a database hiccup, a secret replaced mid-way)
            # never stops the rest of the batch; it stays due and is tried again later
            try:
                results.append(await self.reconcile(tenant, approval_id))
            except Exception as exc:  # noqa: BLE001 - logged, the sweep goes on
                logger.warning("mcp.sweep_failed tenant=%s approval=%s error=%s", tenant,
                               approval_id, type(exc).__name__)
                # a write that keeps failing is put back with a later check, and left for a
                # person after a few, so it can never crowd newer work out of every batch
                await self._postpone(tenant, approval_id)
                results.append(ExecutionResult("not_settled", type(exc).__name__))
        return results

    async def _postpone(self, tenant: str, approval_id: str) -> None:
        """Count a sweep's failure on a due write and push its next check back; never raises."""
        now = self._clock()
        try:
            await self._store.postpone(tenant, approval_id, now=now,
                                       stale_before=now - self._lease,
                                       retry_at=now + self._lease,
                                       max_failures=MAX_SWEEP_FAILURES)
        except Exception as exc:  # noqa: BLE001 - the row stays due; logged
            logger.warning("mcp.postpone_failed tenant=%s approval=%s error=%s", tenant,
                           approval_id, type(exc).__name__)

    async def _gate(self, approval: Approval) -> tuple[_Cleared | None, str | None]:
        """What may carry this write now, or the reason it may not run at all."""
        if approval.expires_at <= self._clock():
            return None, "expired"
        if not approval.is_intact:
            return None, "action_changed"
        server = await self._catalog.approved_server(approval.tenant, approval.server)
        if server is None:
            return None, "server_revoked"
        if server.destination != approval.destination:
            return None, "destination_changed"
        pin = server.tool(approval.tool)
        if pin is None or pin.effect != "write":
            return None, "tool_not_approved"
        if pin.version != approval.tool_version:
            return None, "tool_changed"
        if server.recovery_policy(pin) != dict(approval.recovery_policy):
            return None, "policy_changed"
        if not await self._may_approve(approval, server, pin):
            return None, "access_removed"
        # the access check may be slow: the deadline is checked again once it returned
        if approval.expires_at <= self._clock():
            return None, "expired"
        return _Cleared(server, pin), None

    async def _send(self, approval: Approval, cleared: _Cleared, token: str, *,
                    is_first_send: bool) -> ExecutionResult:
        """Call the destination once for a claimed approval and record how it ended.

        A first send stopped before the call is refused or failed; a resend stopped before
        the call stays unknown, because the first send may still have reached the destination.
        """
        not_sent = (lambda first_status: first_status if is_first_send else UNKNOWN)
        pin = cleared.pin
        outbound = dict(approval.arguments)
        if pin.idempotency_argument:
            outbound[pin.idempotency_argument] = approval.idempotency_key
        try:
            async with self._connector.connect(cleared.server) as connection:
                # Step 1: Compare the server's live tool with the pin, because a tool changed
                # after approval is not the tool that was approved.
                if not await _is_live(connection, pin):
                    return await self._finish(approval, token, not_sent(REFUSED),
                                              {"reason": "tool_changed", "sent": False})
                # Step 2: Run the gate once more right before the call, and check the exact
                # outbound arguments, key included, so that nothing stale or unfit is sent.
                _, reason = await self._gate(approval)
                _, problems = checked_arguments(pin.closed_schema(), outbound)
                if reason is not None or problems:
                    return await self._finish(approval, token, not_sent(REFUSED), {
                        "reason": reason or "arguments_rejected", "sent": False})
                # Step 3: Renew the unexpired claim and check the deadline once that returned,
                # so a process paused past its lease, or a renewal that waited past the expiry,
                # never sends; then call once, and record whatever happens next.
                stop = await self._held(approval, token)
                if stop == "claim_lost":
                    return await self._claim_lost(approval)
                if stop is not None:
                    return await self._finish(approval, token, not_sent(EXPIRED),
                                              {"reason": stop, "sent": False})
                result = await connection.call_tool(pin.name, outbound)
        except McpUnavailable:
            return await self._finish(approval, token, not_sent(FAILED),
                                      {"reason": "server_unreachable", "sent": False})
        except McpOutcomeUnknown:
            return await self._finish(approval, token, UNKNOWN,
                                      {"reason": "no_answer", "sent": True})
        status, outcome = _ending(result, is_first_send=is_first_send)
        return await self._finish(approval, token, status, outcome)

    async def _looked_up(self, approval: Approval, cleared: _Cleared, token: str
                         ) -> ExecutionResult:
        """Settle an unclear write by reading the destination with the write's key."""
        lookup = cleared.server.tool(cleared.pin.lookup_tool)
        # a lookup that is missing or not a read is never called: it could itself be a write
        if lookup is None or lookup.effect != "read":
            return await self._finish(approval, token, UNKNOWN,
                                      {"reason": "lookup_not_a_read", "sent_again": False})
        request = {cleared.pin.idempotency_argument: approval.idempotency_key}
        try:
            async with self._connector.connect(cleared.server) as connection:
                # Step 1: Hold the lookup to the same checks as a write: its live tool against
                # its pin, the whole gate again, and the exact request against its schema.
                if not await _is_live(connection, lookup):
                    return await self._finish(approval, token, UNKNOWN,
                                              {"reason": "lookup_changed", "sent_again": False})
                _, reason = await self._gate(approval)
                _, problems = checked_arguments(lookup.closed_schema(), request)
                if reason is not None or problems:
                    return await self._finish(approval, token, UNKNOWN, {
                        "reason": reason or "lookup_arguments_rejected", "sent_again": False})
                stop = await self._held(approval, token)
                if stop == "claim_lost":
                    return await self._claim_lost(approval)
                if stop is not None:
                    return await self._finish(approval, token, UNKNOWN,
                                              {"reason": stop, "sent_again": False})
                answer = await connection.call_tool(lookup.name, request)
        except (McpUnavailable, McpOutcomeUnknown):
            return await self._finish(approval, token, UNKNOWN,
                                      {"reason": "lookup_unreachable", "sent_again": False})
        # Step 2: Only a found write settles it without a resend; "not found" may be a write
        # still in flight, so it is sent again only to a destination that de-duplicates.
        exists = None if answer.is_error else _exists(answer)
        if exists is True:
            return await self._finish(approval, token, DONE,
                                      {"reason": "verified_written", "sent_again": False})
        if exists is False and cleared.pin.is_deduplicating:
            return await self._send(approval, cleared, token, is_first_send=False)
        return await self._finish(approval, token, UNKNOWN, {
            "reason": "lookup_not_found" if exists is False else "lookup_unclear",
            "sent_again": False})

    async def _held(self, approval: Approval, token: str) -> str | None:
        """None when this token still holds the unexpired claim right now; else why to stop.

        (claim held, before expiry) -> None ; (taken over) -> "claim_lost" ;
        (the expiry passed, even while the renewal waited on a lock) -> "expired"
        """
        if await self._store.renew_claim(approval.tenant, approval.approval_id,
                                         claimed_by=token, now=self._clock()):
            return "expired" if approval.expires_at <= self._clock() else None
        latest = await self._store.get(approval.tenant, approval.approval_id)
        is_mine = latest is not None and latest.status == CLAIMED and latest.claimed_by == token
        return "expired" if is_mine else "claim_lost"

    async def _claim_lost(self, approval: Approval) -> ExecutionResult:
        """Stop without a call: another process took the write over, and it decides."""
        logger.warning("mcp.claim_lost tenant=%s approval=%s", approval.tenant,
                       approval.approval_id)
        latest = await self._store.get(approval.tenant, approval.approval_id)
        return ExecutionResult("already_handled", "claim_lost", latest)

    async def _finish(self, approval: Approval, token: str, status: str,
                      outcome: Mapping[str, Any]) -> ExecutionResult:
        """Record the ending if this token still holds the claim, and log it. An unknown
        ending a later sweep can still settle gets its next check time; one only a person
        can settle gets none, so it never blocks the sweep's queue."""
        now = self._clock()
        is_retryable = (status == UNKNOWN and outcome.get("reason") in RETRYABLE_REASONS
                        and has_recovery(approval.recovery_policy))
        recorded = await self._store.finish(
            approval.tenant, approval.approval_id, claimed_by=token, status=status,
            outcome=outcome, now=now,
            next_check_at=now + self._lease if is_retryable else None)
        logger.info("mcp.write tenant=%s approval=%s status=%s recorded=%s", approval.tenant,
                    approval.approval_id, status, recorded)
        latest = await self._store.get(approval.tenant, approval.approval_id)
        return ExecutionResult(status, outcome.get("reason"), latest)

    async def _refused(self, approval: Approval, status: str, reason: str) -> ExecutionResult:
        """End a pending approval without any call, and say why."""
        await self._store.refuse(approval.tenant, approval.approval_id, status=status,
                                 outcome={"reason": reason, "sent": False}, now=self._clock(),
                                 payload_hash=approval.payload_hash)
        logger.info("mcp.refused tenant=%s approval=%s reason=%s", approval.tenant,
                    approval.approval_id, reason)
        latest = await self._store.get(approval.tenant, approval.approval_id)
        return ExecutionResult(status, reason, latest)


async def _is_live(connection: McpConnection, pin: PinnedTool) -> bool:
    """Whether the server lists the pinned tool now, unchanged."""
    live = next((t for t in await connection.list_tools() if t.name == pin.name), None)
    return live is not None and live.version == pin.version


def _ending(result: ToolCallResult, *, is_first_send: bool) -> tuple[str, dict[str, Any]]:
    """How a destination's answer ends the write, with the answer kept as plain values.

    (an answer) -> done ; (refused before running) -> failed, or unknown on a resend ;
    (the tool reported an error) -> unknown: it may have written before it failed
    """
    outcome: dict[str, Any] = {"sent": True, "text": result.text[:MAX_OUTCOME_TEXT]}
    if result.is_rejected:
        return (FAILED if is_first_send else UNKNOWN), {**outcome, "reason": "rejected"}
    if result.is_error:
        return UNKNOWN, {**outcome, "reason": "destination_error"}
    return DONE, outcome


def _exists(answer: ToolCallResult) -> bool | None:
    """A lookup's yes or no from its structured value or JSON text; None when unclear.

    (structured {"exists": True}) -> True ; (text '{"result": {"exists": false}}') -> False ;
    (text "maybe") -> None
    """
    value: Any = answer.structured
    if value is None:
        try:
            value = json.loads(answer.text)
        except ValueError:
            return None
    if isinstance(value, Mapping) and isinstance(value.get("result"), Mapping):
        value = value["result"]
    found = value.get("exists") if isinstance(value, Mapping) else None
    return found if isinstance(found, bool) else None
