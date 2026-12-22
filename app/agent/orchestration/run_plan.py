"""The run plan: what happens to a message once the classifier has said what it is.

`plan_run` reads an `IntentResult` and writes a `RunSpec`: the outcome, and for an answer the
agent, the tier and the tool groups. It is plain code with no model, no setting and no clock,
so the same result always gives the same plan and every rule can be tested alone.

The rules that keep it safe:
- Doubt may widen what can be read. It never offers a tool that writes.
- Write tools are offered only to the Actions agent, for work that is an action.
- The plan names groups of tools. Which tools a person may really use is still decided by
  their access when the tools are bound; a plan never grants anything.
"""

from __future__ import annotations

from dataclasses import dataclass

from app.agent.contracts import TIERS, ToolPlan
from app.agent.intent.decision import IN_SCOPE, META, OUT_OF_SCOPE, STANDALONE, IntentResult
from app.agent.orchestration.agents import ACTIONS, ANALYST, ASK_AGENTS, AgentRegistry, AgentSpec
from app.agent.orchestration.tiers import tier_for_work, tier_rank

#: what is done with the message
ANSWER, DECLINE, SHORT_REPLY, ASK, CANNOT_YET = "answer", "decline", "short_reply", "ask", "cannot_yet"
__all__ = ["ACTIONS", "ANALYST", "ANSWER", "ASK", "CANNOT_YET", "DECLINE", "DRAWING_GROUP",
           "METRICS_TOOL", "READ_GROUPS", "RunSpec", "SHORT_REPLY", "WRITE_GROUP", "plan_run",
           "tool_plan_of"]

#: capability -> the tool group (registry namespace) that serves it
READ_GROUPS = {"analytics": "analytics", "logs": "logs"}
WRITE_GROUP = "actions"  # reminders, schedules, watches: the capability "tasks"
DRAWING_GROUP = "presentation"
#: the one reusable metrics tool (app/services/analytics_agent/metric_tools.py): a question naming
#: a published metric covered at the person's site is offered it alone among the data tools, so
#: a governed figure always comes from the dictionary (fourth review of Gate 2 step M)
METRICS_TOOL = "get_metric"
SHORT_REPLY_TIER = "small"


@dataclass(frozen=True, slots=True)
class RunSpec:
    """The plan for one message. For any outcome but `answer` there is no agent, no tier worth
    a tool and no tool group: nothing can be read or written."""

    outcome: str  # answer | decline | short_reply | ask | cannot_yet
    agent: str | None = None
    tier: str | None = None
    tool_groups: frozenset[str] = frozenset()
    #: the earlier subject the answer carries, or None when the question stands alone
    focus: str | None = None
    #: the subjects to offer when the outcome is `ask`; empty = ask to rephrase
    clarify_options: tuple[str, ...] = ()
    #: the one tool an allowed command names; its group is cut down to it
    command_tool: str | None = None


def plan_run(
    intent: IntentResult, *, is_presentation_on: bool, command_tool: str | None = None,
    agents: AgentRegistry = ASK_AGENTS, names_published_metric: bool = False,
) -> RunSpec:
    """The plan for a classified message.

    (lookup on analytics) -> answer by the Analyst on the fast tier with the analytics tools ;
    (out of scope) -> decline ; (a greeting) -> short reply, no tools ;
    (two subjects too close) -> ask, offering both ;
    (work "action" with tasks) -> answer by the Actions agent, its write tools offered ;
    (an allowed /remind-me, command_tool "propose_reminder") -> the Actions agent with that
    one tool of the write group ; (a registry that gives diagnosis its own agent) -> that agent
    """
    # Step 1: Stop first for what is not a warehouse question, because nothing after this
    # point should run for a message that is off topic or only a greeting.
    if intent.scope == OUT_OF_SCOPE:
        return RunSpec(outcome=DECLINE)
    if intent.scope == META:
        return RunSpec(outcome=SHORT_REPLY, tier=SHORT_REPLY_TIER)
    assert intent.scope == IN_SCOPE, intent.scope
    # Step 2: Say "cannot do that yet" before asking anything, otherwise a person would be
    # asked which subject they mean for a request that no tool can serve either way.
    # A command the person is allowed to use names its own tool, so it is never refused here,
    # and neither is a question naming a published business metric: the dictionary serves it,
    # whatever the classifier voted (plan C10, review of step M).
    if (intent.is_unsupported_candidate and intent.work_override is None
            and not names_published_metric):
        return RunSpec(outcome=CANNOT_YET)
    if intent.needs_clarification:
        return RunSpec(outcome=ASK, clarify_options=intent.clarify_options)
    # Step 3: Pick the agent from the work alone, as the registry declares it. The registry
    # was checked when built: only action work reaches an agent that writes, and unknown work
    # goes to one that only reads (chunk 407).
    agent = agents.for_work(intent.work)
    # Step 4: A question naming a covered published metric reads it through the metrics tool
    # alone, never through an ad hoc tool that could give a figure the dictionary would refuse
    # (a date no mapping covers). An allowed command and an agent that writes keep their tools.
    if names_published_metric and command_tool is None and not agent.can_write:
        groups = {"analytics"} | ({DRAWING_GROUP} if is_presentation_on else set())
        return RunSpec(outcome=ANSWER, agent=agent.name, tier=_tier(intent.work, agent),
                       tool_groups=frozenset(groups),
                       focus=None if intent.focus == STANDALONE else intent.focus,
                       command_tool=METRICS_TOOL)
    return RunSpec(
        outcome=ANSWER,
        agent=agent.name,
        tier=_tier(intent.work, agent),
        tool_groups=_tool_groups(intent, agent, is_presentation_on=is_presentation_on),
        focus=None if intent.focus == STANDALONE else intent.focus,
        # Only the rule layer's override makes this run "the command". A tool name handed in
        # for any other work is dropped: naming a tool must never grant it.
        command_tool=command_tool if intent.work_override == "action" else None,
    )


def tool_plan_of(spec: RunSpec) -> ToolPlan:
    """The plan's tools as the registry reads them.

    (answer with {analytics, actions}, command_tool "propose_reminder") -> ToolPlan of those ;
    (decline, short reply, ask, cannot yet) -> ToolPlan(no group): nothing is bound
    """
    return ToolPlan(groups=spec.tool_groups, command_tool=spec.command_tool)


def _tier(work: str, agent: AgentSpec) -> str:
    """The tier the work needs, raised to the agent's declared minimum.

    ("lookup", analyst) -> "fast" ; ("unknown", analyst) -> "strong" ;
    ("action", actions) -> "standard"
    """
    return TIERS[max(tier_rank(tier_for_work(work)), tier_rank(agent.minimum_tier))]


def _tool_groups(
    intent: IntentResult, agent: AgentSpec, *, is_presentation_on: bool
) -> frozenset[str]:
    """The groups of tools the agent is offered, never beyond what it declares.

    (analyst, {analytics, logs}) -> both ; (analyst, nothing clearly wanted) -> every group it
    reads ; (analyst, {tasks}) -> every group it reads, no write group ;
    (actions, {analytics, tasks}) -> analytics and actions ; drawing on -> plus presentation
    """
    wanted = {group for capability, group in READ_GROUPS.items()
              if capability in intent.capabilities} & agent.read_groups
    if agent.can_write:
        # an action keeps its own tools whatever the model scored; it reads only what it asked for
        groups = wanted | agent.write_groups
    else:
        # Doubt widens reading: when no read group is clearly wanted, all of them stay offered.
        groups = wanted or set(agent.read_groups)
    # Drawing needs data to draw, so it rides only with at least one group that reads.
    if is_presentation_on and groups & set(READ_GROUPS.values()):
        groups.add(DRAWING_GROUP)
    return frozenset(groups)
