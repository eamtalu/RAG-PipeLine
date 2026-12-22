"""The actions the weekly review may propose, by a fixed rule in code (Gate 2 step L).

Review never decides to act. After the brief is written, this rule reads its checked relations:
for each correlation between a handheld that was offline and a route that left late, it
proposes one task, "Check handheld <device>", through the one task tool the routine names
explicitly (`TaskTool`). The proposal is stored by the MCP executor (`app/agent/mcp`) before
the brief is delivered, and nothing is written until the bound person presses Approve.

Example: H-07 offline 14:00-16:00 Thursday and route 14 planned 14:10, left 16:10 -> one
proposal "Check handheld H-07" ; a week with no such correlation, or a routine that names no
task tool, or a tool the tenant no longer approves -> no proposal and no card.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Mapping

from app.agent.mcp.approvals import Approval, ProposedAction
from app.agent.mcp.executor import ProposalRefused
from app.agent.mcp.namespace import Proposer
from app.agent.mcp.pins import McpCatalog
from app.agent.workflows.weekly_review.contracts import Brief, Fact

logger = logging.getLogger(__name__)

#: the metric of an observation that a handheld was offline for an interval
HANDHELD_OFFLINE = "handheld_offline"
#: the metric of an observation that a route left later than planned
LATE_DEPARTURE = "late_departure"
#: the workflow step the proposals belong to, part of each operation's identity
STEP = "review"


@dataclass(frozen=True)
class TaskTool:
    """The one approved MCP write tool a routine names for its tasks, and the argument that
    carries the task's title; nothing else of the tool is filled in."""

    server: str
    tool: str
    title_argument: str
    #: the argument that names the site the task is for, filled with the week's site; the
    #: tool's pin must declare the same argument, so the task is checked against that site
    site_argument: str | None = None

    @classmethod
    def from_config(cls, raw: Mapping[str, Any] | None) -> TaskTool | None:
        """The configured tool, or None when the routine names none or names it incompletely.

        >>> TaskTool.from_config({"server": "tasks", "tool": "create_task",
        ...                       "title_argument": "title"}).tool
        'create_task'
        >>> TaskTool.from_config({"server": "tasks"}) is None
        True
        """
        raw = raw or {}
        values = [str(raw.get(name) or "").strip() for name in ("server", "tool",
                                                                 "title_argument")]
        site_argument = str(raw.get("site_argument") or "").strip() or None
        return cls(*values, site_argument=site_argument) if all(values) else None


@dataclass(frozen=True)
class TaskIdea:
    """One task the rule found reason for, with the facts that are the reason."""

    title: str
    device: str
    fact_ids: tuple[str, ...]


def task_ideas(brief: Brief) -> tuple[TaskIdea, ...]:
    """One task per handheld whose offline interval a checked correlation ties to a late route.

    (H-07 offline correlated with route 14 late) -> (TaskIdea("Check handheld H-07", ...),) ;
    (no relation, or a relation of two figures) -> ()
    """
    facts: dict[str, Fact] = {f.id: f for s in brief.sections for f in s.facts}
    ideas: dict[str, TaskIdea] = {}
    for relation in brief.relations:
        if relation.kind != "correlation":
            continue
        related = [facts[i] for i in relation.fact_ids if i in facts]
        offline = [f for f in related if f.kind == "observation"
                   and f.metric == HANDHELD_OFFLINE and f.entity]
        late = [f for f in related if f.kind == "observation" and f.metric == LATE_DEPARTURE]
        # one handheld and at least one late route: the rule's exact shape, nothing looser
        if len(offline) != 1 or not late:
            continue
        device = offline[0].entity
        if device not in ideas:
            ideas[device] = TaskIdea(title=f"Check handheld {device}", device=device,
                                     fact_ids=tuple(relation.fact_ids))
    return tuple(ideas[device] for device in sorted(ideas))


async def propose_tasks(brief: Brief, *, tool: TaskTool | None, proposer: Proposer,
                        catalog: McpCatalog, tenant: str, site: str, approver: str,
                        run_id: str, run_scope: Mapping[str, Any]) -> tuple[Approval, ...]:
    """The stored proposals of the brief's task ideas, through the routine's task tool.

    (one idea, tasks/create_task approved as a write) -> (Approval(pending),) ;
    (no idea, no tool, or the tool not an approved write) -> ()
    """
    ideas = task_ideas(brief)
    if not ideas or tool is None:
        return ()
    # Step 1: Read the tool's current pin, so a proposal is bound to what is approved now; a
    # tool that is not an approved write of the tenant gives no card at all.
    server = await catalog.approved_server(tenant, tool.server)
    pin = server.tool(tool.tool) if server is not None else None
    if pin is None or pin.effect != "write" or pin.site_argument != tool.site_argument:
        logger.info("weekly_review.no_task_tool tenant=%s server=%s tool=%s", tenant,
                    tool.server, tool.tool)
        return ()
    # Step 2: Propose each idea under the run's id and this step, so a resumed run proposes
    # the same operation again and finds it, never a second one.
    approvals = []
    for idea in ideas:
        action = ProposedAction(
            tenant=tenant, server=server.server, destination=server.destination,
            tool=pin.name, tool_version=pin.version,
            recovery_policy=server.recovery_policy(pin),
            arguments={tool.title_argument: idea.title,
                       **({tool.site_argument: site} if tool.site_argument else {})},
            approver=approver,
            proposed_by=run_id, step=STEP, summary=f"Open a task: {idea.title}",
            run_scope=dict(run_scope))
        try:
            approvals.append(await proposer.propose(action))
        except ProposalRefused as exc:
            logger.info("weekly_review.task_refused tenant=%s device=%s reason=%s", tenant,
                        idea.device, exc)
    return tuple(approvals)
