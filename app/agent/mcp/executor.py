"""The backend executor of approved MCP writes: each runs at most once, from code, never a model.

`propose` stores a proposal as a pending approval, after checking the tool is a pinned write of
a server the tenant still approves; the Approve card is sent only after that (plan C5).
`approve` is what an Approve press calls. Before anything is sent it checks, in order:
    the presser is the one person bound to the approval      -> else not_your_approval
    the approval is still pending                            -> else already_handled
    it has not expired                                       -> else expired
    the action is the one the person saw, unchanged          -> else action_changed
    the server is still approved and the tool's pin unchanged -> else server_revoked /
                                                                tool_not_approved / tool_changed
    the person may still approve this write                  -> else access_removed
then claims the approval atomically (the stored intent, with its idempotency key), rechecks the
server's live tool against the pin, and calls once.

`reconcile` settles a write whose outcome is unclear after a crash or a lost answer: with a
destination pinned as de-duplicating on its key, the write is sent again with the same key;
otherwise it is left "unknown, check by hand" and nothing is sent again.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable, Mapping

from app.agent.mcp.approvals import (
    CLAIMED, DEFAULT_APPROVAL_TTL, DONE, EXPIRED, FAILED, PENDING, REFUSED, UNKNOWN, Approval,
    ApprovalStore, ProposedAction, idempotency_key)
from app.agent.mcp.connection import (
    McpConnector, McpOutcomeUnknown, McpUnavailable, ToolCallResult)
from app.agent.mcp.pins import McpCatalog, PinnedTool, ServerApproval

logger = logging.getLogger(__name__)

#: Whether a person may still approve this write now: (tenant, approver, server, pin) -> bool.
#: The host answers from the person's current access, never from the approval's own record.
ApproverAccess = Callable[[str, str, ServerApproval, PinnedTool], Awaitable[bool]]

#: how long a claimed write may go without an answer before `reconcile` may take it over
DEFAULT_CLAIM_LEASE = timedelta(minutes=10)
#: the most characters of a destination's answer kept on the approval
MAX_OUTCOME_TEXT = 2000


class ProposalRefused(Exception):
    """A proposal that cannot be stored: the tool is not an approved write of the tenant."""


@dataclass(frozen=True, slots=True)
class ExecutionResult:
    """What an Approve press or a reconcile ended in, for the card and the log.

    status: done | failed | unknown | refused | expired | already_handled | not_found
    """

    status: str
    reason: str | None = None
    approval: Approval | None = None


def _now() -> datetime:
    return datetime.now(timezone.utc)


class ApprovedActionExecutor:
    """Stores proposals and runs approved MCP writes once."""

    def __init__(self, *, store: ApprovalStore, catalog: McpCatalog, connector: McpConnector,
                 may_approve: ApproverAccess, clock: Callable[[], datetime] = _now,
                 lease: timedelta = DEFAULT_CLAIM_LEASE,
                 new_id: Callable[[], str] = lambda: uuid.uuid4().hex) -> None:
        self._store = store
        self._catalog = catalog
        self._connector = connector
        self._may_approve = may_approve
        self._clock = clock
        self._lease = lease
        self._new_id = new_id

    async def propose(self, action: ProposedAction, *,
                      ttl: timedelta = DEFAULT_APPROVAL_TTL) -> Approval:
        """The stored pending approval of a proposal; ProposalRefused when it cannot be one.

        (create_task, pinned write of an approved server) -> Approval(pending) ;
        (a read tool, or a revoked server, or a changed pin) -> ProposalRefused
        """
        # Step 1: Recheck the pin now, because the server may have been revoked or the tool
        # changed since the model was offered it; a proposal for it could never be approved.
        _, pin, reason = await self._pinned_write(action.tenant, action.server, action.tool,
                                                  action.tool_version)
        if reason is not None:
            raise ProposalRefused(reason)
        # Step 2: Refuse a proposal that carries the idempotency key itself, because the key
        # is the executor's to set, once per approval.
        if pin.idempotency_argument and pin.idempotency_argument in action.arguments:
            raise ProposalRefused(f"{pin.idempotency_argument} is set by the executor")
        # Step 3: Store it pending before any card is sent, so that an Approve press always
        # finds the exact action it was shown.
        approval = Approval.of(action, approval_id=self._new_id(), now=self._clock(), ttl=ttl)
        await self._store.create(approval)
        logger.info("mcp.proposed tenant=%s approval=%s server=%s tool=%s", action.tenant,
                    approval.approval_id, action.server, action.tool)
        return approval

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
        # Step 2: Check everything that could make the write other than what was approved,
        # before the claim, so that a refused approval never shows as attempted.
        now = self._clock()
        if approval.expires_at <= now:
            return await self._refused(approval, EXPIRED, "expired", now)
        if seen_payload_hash != approval.payload_hash or not approval.is_intact:
            return await self._refused(approval, REFUSED, "action_changed", now)
        server, pin, reason = await self._pinned_write(tenant, approval.server, approval.tool,
                                                       approval.tool_version)
        if reason is not None:
            return await self._refused(approval, REFUSED, reason, now)
        if not await self._may_approve(tenant, approver, server, pin):
            return await self._refused(approval, REFUSED, "access_removed", now)
        # Step 3: Claim it in one conditional update, the stored intent with its key, so that
        # two presses (or two processes) write once.
        token = self._new_id()
        key = idempotency_key(tenant, approval_id, approval.payload_hash)
        if not await self._store.try_claim(tenant, approval_id, claimed_by=token,
                                           idempotency_key=key, now=now):
            latest = await self._store.get(tenant, approval_id)
            return ExecutionResult("already_handled", latest.status if latest else None, latest)
        claimed = await self._store.get(tenant, approval_id)
        return await self._send(claimed, server, pin, token, is_first_send=True)

    async def reconcile(self, tenant: str, approval_id: str) -> ExecutionResult:
        """Settle a write whose outcome is unclear: same-key retry, or left for a person.

        (crashed after the call, destination de-duplicates by key) -> retried with the same
        key, done ; (no such guarantee) -> unknown, nothing sent ; (done) -> already_handled
        """
        approval = await self._store.get(tenant, approval_id)
        if approval is None:
            return ExecutionResult("not_found")
        now = self._clock()
        is_stale = (approval.status == CLAIMED and approval.claimed_at is not None
                    and approval.claimed_at < now - self._lease)
        if not (is_stale or approval.status == UNKNOWN):
            return ExecutionResult("already_handled", approval.status, approval)
        server, pin, reason = await self._pinned_write(tenant, approval.server, approval.tool,
                                                       approval.tool_version)
        can_resend = reason is None and pin.idempotency_argument is not None
        # Step 1: Leave an unknown write as it is when it cannot be sent safely again, because
        # resending without a key the destination honours could write twice.
        if approval.status == UNKNOWN and not can_resend:
            return ExecutionResult(UNKNOWN, reason or "no_idempotency_guarantee", approval)
        # Step 2: Take the write over once, so that two sweeps never both resend it.
        token = self._new_id()
        if not await self._store.try_reclaim(tenant, approval_id, claimed_by=token, now=now,
                                             stale_before=now - self._lease):
            latest = await self._store.get(tenant, approval_id)
            return ExecutionResult("already_handled", latest.status if latest else None, latest)
        claimed = await self._store.get(tenant, approval_id)
        if not can_resend:
            return await self._finish(claimed, token, UNKNOWN, {
                "reason": reason or "no_idempotency_guarantee", "sent_again": False})
        # Step 3: Send it again with the key stored at the first claim, which the destination
        # de-duplicates on, so the retry cannot add a second task.
        return await self._send(claimed, server, pin, token, is_first_send=False)

    async def _pinned_write(self, tenant: str, server_name: str, tool: str, version: str
                            ) -> tuple[Any, Any, str | None]:
        """The approved server and pin for this write, or the reason it may not run."""
        server = await self._catalog.approved_server(tenant, server_name)
        if server is None:
            return None, None, "server_revoked"
        pin = server.tool(tool)
        if pin is None or pin.effect != "write":
            return server, None, "tool_not_approved"
        if pin.version != version:
            return server, pin, "tool_changed"
        return server, pin, None

    async def _send(self, approval: Approval, server: ServerApproval, pin: PinnedTool,
                    token: str, *, is_first_send: bool) -> ExecutionResult:
        """Call the destination once for a claimed approval and record how it ended.

        A retry that cannot be sent leaves the write unknown, not failed: the first send
        may still have reached the destination.
        """
        not_sent = FAILED if is_first_send else UNKNOWN
        arguments = dict(approval.arguments)
        if pin.idempotency_argument:
            arguments[pin.idempotency_argument] = approval.idempotency_key
        try:
            async with self._connector.connect(server) as connection:
                # Step 1: Compare the server's live tool with the pin right before the call,
                # because a tool changed after approval is not the tool that was approved.
                live = next((t for t in await connection.list_tools() if t.name == pin.name),
                            None)
                if live is None or live.version != pin.version:
                    return await self._finish(approval, token,
                                              REFUSED if is_first_send else UNKNOWN,
                                              {"reason": "tool_changed", "sent": False})
                # Step 2: Call once; whatever happens next is recorded, never retried here.
                result = await connection.call_tool(pin.name, arguments)
        except McpUnavailable:
            return await self._finish(approval, token, not_sent,
                                      {"reason": "server_unreachable", "sent": False})
        except McpOutcomeUnknown:
            return await self._finish(approval, token, UNKNOWN,
                                      {"reason": "no_answer", "sent": True})
        return await self._finish(approval, token, FAILED if result.is_error else DONE,
                                  _outcome(result))

    async def _finish(self, approval: Approval, token: str, status: str,
                      outcome: Mapping[str, Any]) -> ExecutionResult:
        """Record the ending if this token still holds the claim, and log it."""
        now = self._clock()
        recorded = await self._store.finish(approval.tenant, approval.approval_id,
                                            claimed_by=token, status=status, outcome=outcome,
                                            now=now)
        logger.info("mcp.write tenant=%s approval=%s status=%s recorded=%s", approval.tenant,
                    approval.approval_id, status, recorded)
        latest = await self._store.get(approval.tenant, approval.approval_id)
        return ExecutionResult(status, outcome.get("reason"), latest)

    async def _refused(self, approval: Approval, status: str, reason: str, now: datetime
                       ) -> ExecutionResult:
        """End a pending approval without any call, and say why."""
        await self._store.refuse(approval.tenant, approval.approval_id, status=status,
                                 outcome={"reason": reason, "sent": False}, now=now)
        logger.info("mcp.refused tenant=%s approval=%s reason=%s", approval.tenant,
                    approval.approval_id, reason)
        latest = await self._store.get(approval.tenant, approval.approval_id)
        return ExecutionResult(status, reason, latest)


def _outcome(result: ToolCallResult) -> dict[str, Any]:
    """The destination's answer as plain values, its text cut to a bounded length.

    (ToolCallResult(False, '{"task_id": "T-1"}')) -> {"sent": True, "text": '{"task_id": ...'}
    """
    outcome: dict[str, Any] = {"sent": True, "text": result.text[:MAX_OUTCOME_TEXT]}
    if result.is_error:
        outcome["reason"] = "destination_error"
    return outcome
