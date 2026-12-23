"""The Approve button of an Approval card (Gate 2 step L, contract 3.61 `mcp_approve`).

A press names the approval and the revision the card showed. The backend executor of step K
decides, never a model: only the bound person, only that revision, only with the access they
hold now, and the write runs at most once; a second press, an old card or lost access writes
nothing and says why. The answer is one line and a receipt.

Example: Sam presses Approve on "Open a task: Check handheld H-07" -> "Done: Open a task:
Check handheld H-07" and one task on the destination ; Sam presses again -> "Already handled
(done)" and nothing more is written.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any, Callable

from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.mcp.connection import SdkMcpConnector
from app.agent.mcp.executor import (
    DEFAULT_CLAIM_LEASE, ApprovedActionExecutor, ExecutionResult)
from app.agent.mcp.rows import RowApprovalStore, RowMcpCatalog
from app.services.mcp.host import approver_access, server_token
from app.services.mcp.rows import PostgresMcpRows
from app.services.teams.command_outcome import CommandOutcome, receipt
from app.services.teams.contracts import QuestionJob

logger = logging.getLogger(__name__)

KINDS = ("mcp_approve",)

#: what the bound person reads for each ending, by the approval's stored status
LINES = {
    "done": "Done: {summary}",
    "failed": "Not done: {summary} ({reason})",
    "unknown": "Sent, but the result is not known: {summary}. It needs checking by hand.",
    "unknown_checking": "Sent, but the result is not known yet: {summary}. It is being checked "
                        "automatically.",
    "out_of_date": "This card is out of date: {summary} was proposed again. Use the newest card.",
    "claimed": "Being carried out now: {summary}. Nothing more is needed from you.",
    "pending": "Not done yet: {summary}.",
    "refused": "Not done: {summary} ({reason})",
    "expired": "Not done: {summary}. The approval expired.",
}
#: what anyone else reads, and what a missing approval reads: nothing about the action, so a
#: press can never reveal someone else's proposal
UNAVAILABLE = "That approval is not available."
#: the receipt status each stored status is shown with; only a confirmed write reads as done
RECEIPT_STATUS = {"done": "done", "claimed": "needs_approval", "pending": "needs_approval",
                  "unknown": "needs_approval"}


class McpApprovals:
    """Runs `mcp_approve` presses through the backend executor."""

    def __init__(self, session_factory: Callable[[], AsyncSession], *, connector: Any = None,
                 clock: Callable[..., Any] | None = None) -> None:
        rows = PostgresMcpRows(session_factory)
        self.executor = ApprovedActionExecutor(
            store=RowApprovalStore(rows), catalog=RowMcpCatalog(rows),
            connector=connector or SdkMcpConnector(secret_for=server_token(session_factory)),
            may_approve=approver_access(session_factory),
            **({"clock": clock} if clock else {}))

    async def run(self, job: QuestionJob) -> CommandOutcome:
        """One press: the line and the receipt. (Sam, pending H-07 card) -> "Done: ..." ;
        (a press without an approval id) -> ValueError"""
        payload = job.command.payload or {}
        approval_id, revision = str(payload.get("approval_id") or ""), str(
            payload.get("revision") or "")
        if not approval_id or not revision:
            raise ValueError("an approval press names its approval_id and revision")
        result = await self.executor.approve(job.customer_code, approval_id,
                                              approver=job.sender_object_id,
                                              seen_revision=revision)
        text = line_of(result)
        shown = _shown_status(result)
        return CommandOutcome(text, (receipt(
            text, status=RECEIPT_STATUS.get(shown or "", "refused"),
            reference=approval_id[:12] if shown else None),))


def _shown_status(result: ExecutionResult) -> str | None:
    """The status the person is told: the approval's own stored one after this press, so a
    second press while the first runs, or after an unclear outcome, never reads as done; None
    when the presser may learn nothing about it.

    (not_your_approval) -> None ; (already_handled, stored unknown) -> "unknown"
    """
    if result.approval is None or result.reason == "not_your_approval":
        return None
    return result.approval.status


def line_of(result: ExecutionResult) -> str:
    """The sentence for one press, from the approval's stored status.

    >>> line_of(ExecutionResult("not_found"))
    'That approval is not available.'
    >>> line_of(ExecutionResult("refused", "not_your_approval"))
    'That approval is not available.'
    """
    shown = _shown_status(result)
    if shown is None:
        return UNAVAILABLE
    stored = result.approval
    # a card of an earlier revision is told so, whatever the newer proposal's state
    if result.reason == "action_changed" and shown == "pending":
        shown = "out_of_date"
    if shown == "unknown" and stored.next_check_at is not None:
        shown = "unknown_checking"
    reason = ((stored.outcome or {}).get("reason") or result.reason or shown).replace("_", " ")
    return LINES.get(shown, LINES["refused"]).format(summary=stored.summary, reason=reason)


async def sweep_due_writes(session_factory: Callable[[], AsyncSession], *,
                           connector: Any = None,
                           now: Callable[[], datetime] | None = None) -> int:
    """Settle every write that is due, tenant by tenant, one batch each: a claim whose process
    stopped, or an unknown write whose next check has come (step K's reconcile). A write only a
    person can settle is never in a batch. Returns how many were looked at.

    (a stale claim of acme, no recovery way) -> 1, left unknown for a person, nothing sent
    """
    clock = now or (lambda: datetime.now(timezone.utc))
    approvals = McpApprovals(session_factory, connector=connector, clock=clock)
    rows = PostgresMcpRows(session_factory)
    store = RowApprovalStore(rows)
    moment = clock()
    lease = DEFAULT_CLAIM_LEASE
    looked_at = 0
    for tenant in await rows.tenants_with_due(now=moment, stale_before=moment - lease):
        results = await approvals.executor.sweep(tenant, store)
        looked_at += len(results)
        logger.info("mcp.sweep tenant=%s settled=%d", tenant, len(results))
    return looked_at
