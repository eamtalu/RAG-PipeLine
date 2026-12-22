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

from typing import Any, Callable

from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.mcp.connection import SdkMcpConnector
from app.agent.mcp.executor import ApprovedActionExecutor, ExecutionResult
from app.agent.mcp.rows import RowApprovalStore, RowMcpCatalog
from app.services.mcp.host import approver_access, server_token
from app.services.mcp.rows import PostgresMcpRows
from app.services.teams.command_outcome import CommandOutcome, receipt
from app.services.teams.contracts import QuestionJob

KINDS = ("mcp_approve",)

#: what the person reads for each ending, by status; the reason is added in words where known
LINES = {
    "done": "Done: {summary}",
    "failed": "Not done: {summary} ({reason})",
    "unknown": "Sent, but the result is not known: {summary}. It needs checking by hand.",
    "refused": "Not done: {summary} ({reason})",
    "expired": "Not done: {summary}. The approval expired.",
    "already_handled": "Already handled ({reason}): {summary}",
    "not_found": "That approval is no longer available.",
}
#: the receipt status each ending is shown with
RECEIPT_STATUS = {"done": "done", "already_handled": "done"}


class McpApprovals:
    """Runs `mcp_approve` presses through the backend executor."""

    def __init__(self, session_factory: Callable[[], AsyncSession], *, connector: Any = None,
                 clock: Callable[..., Any] | None = None) -> None:
        rows = PostgresMcpRows(session_factory)
        self._executor = ApprovedActionExecutor(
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
        result = await self._executor.approve(job.customer_code, approval_id,
                                              approver=job.sender_object_id,
                                              seen_revision=revision)
        text = line_of(result)
        return CommandOutcome(text, (receipt(
            text, status=RECEIPT_STATUS.get(result.status, "refused"),
            reference=approval_id[:12]),))


def line_of(result: ExecutionResult) -> str:
    """The sentence for one ending.

    >>> line_of(ExecutionResult("not_found"))
    'That approval is no longer available.'
    """
    summary = result.approval.summary if result.approval is not None else "the action"
    reason = (result.reason or result.status).replace("_", " ")
    return LINES.get(result.status, LINES["refused"]).format(summary=summary, reason=reason)
