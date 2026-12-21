"""Mode `on`: the gateway classifies a question, plans it, and decides what happens next.

`route` is called once per request, after admission. With the mode off or shadow it changes
nothing. With the mode on it asks the classifier first and turns the result into a plan
(`app/agent/orchestration/run_plan.py`). Then either a fixed reply ends the request without an
answer model (off topic, a greeting, "I can't do that yet", "you may not do that", "which one
did you mean?"), or the request goes on to the runtime carrying its plan: the tier, the tools
it may be shown and, when it refers back, the one earlier subject it is about.

A routed answer is sent no earlier turn. It gets the chosen subject's fields as a data note and
fetches every figure again, so an unrelated earlier answer can never leak into it.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Any, Sequence

from app.agent.context.shortlist import Shortlist
from app.agent.context.subjects import subject_note
from app.agent.contracts import AgentRequest, AgentResult, ExecutionContext, RunSettings
from app.agent.gateway import replies
from app.agent.gateway.context import with_tier
from app.agent.gateway.memory import load_shortlist
from app.agent.gateway.ports import AgentRuntime, SubjectStore
from app.agent.gateway.shadow import ON, ShadowClassifier
from app.agent.gateway.usage_log import CLARIFIED, FIXED_REPLY
from app.agent.profiles.version import code_version
from app.agent.orchestration.run_plan import (
    ACTIONS,
    ANSWER,
    ASK,
    CANNOT_YET,
    DECLINE,
    DRAWING_GROUP,
    SHORT_REPLY,
    WRITE_GROUP,
    RunSpec,
    plan_run,
    tool_plan_of,
)
from app.agent.runtime.trace import RunTrace

OFF_TOPIC, NO_PERMISSION = "off_topic", "no_permission"


@dataclass(frozen=True, slots=True)
class Routed:
    """What `route` decided: either a fixed reply, or the request to run with its context and
    the earlier turns it may be sent."""

    context: ExecutionContext
    request: AgentRequest
    prior_turns: Sequence[dict]
    fixed: AgentResult | None = None


async def route(
    classifier: ShadowClassifier | None,
    runtime: AgentRuntime,
    context: ExecutionContext,
    request: AgentRequest,
    prior_turns: Sequence[dict],
    run_settings: RunSettings,
    trace: RunTrace,
    subject_store: SubjectStore | None,
) -> Routed:
    """The request as it should run, or the fixed reply that ends it.

    (mode off or shadow) -> the request, context and earlier turns unchanged ;
    (mode on, a lookup) -> the request with its plan, on the fast tier, no earlier turn ;
    (mode on, off topic) -> a declined result, the runtime never runs
    """
    if classifier is None or run_settings.classifier_mode != ON:
        return Routed(context, request, prior_turns)
    # Step 1: Read the earlier subjects and score the message, before anything is answered.
    listed = await load_shortlist(subject_store, request, now=context.started_at)
    intent, kind, detail = await classifier.classify(
        context, request, run_settings, trace, subjects=listed.options, mode=ON
    )
    trace.record_event(kind, detail)
    # Step 2: A classifier that failed is never guessed around: the person is asked to say
    # it again, and no answer model and no tool runs.
    if intent is None:
        return _fixed(context, request, trace, replies.REPHRASE, outcome=CLARIFIED)
    spec = plan_run(
        intent,
        is_presentation_on=DRAWING_GROUP in runtime.profile.namespaces,
        command_tool=request.command_tool,
    )
    if spec.outcome != ANSWER:
        return _fixed_for(spec, runtime, context, request, trace, listed)
    # Step 3: Hand the plan to the run: the tools it may be shown, the tier, and the one
    # subject it refers to. Earlier turns are left out on purpose.
    planned = replace(
        request, tool_plan=tool_plan_of(spec), tier=spec.tier, text=_text(request, spec, listed)
    )
    # Step 4: Say "you may not do that" before any answer model runs, when what was asked
    # for is exactly what the person's permissions took away.
    if _is_refused(spec, runtime, planned):
        return _fixed(context, request, trace, replies.NO_PERMISSION,
                      stop_reason="declined", declined=NO_PERMISSION)
    return Routed(with_tier(context, planned, run_settings), planned, ())


def _text(request: AgentRequest, spec: RunSpec, listed: Shortlist) -> str:
    """The question for the answer model, with the chosen subject under it when there is one.

    (focus "s7", a shortlist holding s7) -> the text, a blank line, the subject as data ;
    (a question that stands alone) -> the text unchanged
    """
    subject = listed.subject(spec.focus) if spec.focus else None
    return request.text if subject is None else f"{request.text}\n\n{subject_note(subject)}"


def _is_refused(spec: RunSpec, runtime: AgentRuntime, planned: AgentRequest) -> bool:
    """Whether the person's permissions took away the very thing this request is for. A hidden
    tool the request does not need never refuses it.

    (/create-user, its tool withheld) -> True ; (an action with no tool that writes left) ->
    True ; (a figure asked by someone who may not manage users) -> False
    """
    shown, withheld = runtime.shown_tools(planned)
    if spec.command_tool is not None:
        return spec.command_tool in withheld
    if spec.agent != ACTIONS:
        return False
    return bool(withheld) and not any(tool.namespace == WRITE_GROUP for tool in shown)


def _fixed_for(
    spec: RunSpec, runtime: AgentRuntime, context: ExecutionContext, request: AgentRequest,
    trace: RunTrace, listed: Shortlist,
) -> Routed:
    """The fixed reply of a plan that is not an answer.

    (decline) -> the profile's own decline text ; (short reply) -> the greeting ;
    (cannot yet) -> the cannot-yet text ; (ask, two subjects) -> "which of these?" with both ;
    (ask, nothing to offer) -> a request to rephrase
    """
    if spec.outcome == DECLINE:
        return _fixed(context, request, trace, runtime.profile.decline,
                      stop_reason="declined", declined=OFF_TOPIC)
    if spec.outcome == SHORT_REPLY:
        return _fixed(context, request, trace, replies.GREETING, outcome=FIXED_REPLY)
    if spec.outcome == CANNOT_YET:
        return _fixed(context, request, trace, replies.CANNOT_YET, outcome=FIXED_REPLY)
    assert spec.outcome == ASK, spec.outcome
    offered = {option.id: option.summary for option in listed.options}
    lines = [offered[subject_id] for subject_id in spec.clarify_options if subject_id in offered]
    text = replies.which_one(lines) if lines else replies.REPHRASE
    return _fixed(context, request, trace, text, outcome=CLARIFIED)


def _fixed(
    context: ExecutionContext, request: AgentRequest, trace: RunTrace, text: str, *,
    stop_reason: Any = "end_turn", declined: str | None = None, outcome: str | None = None,
) -> Routed:
    """A reply written by code: no answer model, no tool, and a trace that still holds the
    classifier's call and its event.

    ("I can't do that yet...", outcome="fixed_reply") -> Routed(fixed=AgentResult(...))
    """
    result = AgentResult(
        answer=text, stop_reason=stop_reason, model=context.model.name, declined=declined,
        request_id=context.request_id, trace_id=context.trace_id, code_version=code_version(),
        usage=trace.usage, outcome=outcome,
    )
    return Routed(context, request, (), fixed=replace(result, trace=trace.finish(context, request, result)))
