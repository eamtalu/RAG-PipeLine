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

import json

from app.agent.context.shortlist import Shortlist, summary_of
from app.agent.context.subjects import CLARIFICATION_ANSWER, FocusSubject, subject_note
from app.agent.contracts import AgentRequest, AgentResult, ExecutionContext, RunSettings
from app.agent.gateway import replies
from app.agent.gateway.context import with_tier
from app.agent.gateway.choices import close_open, intent_from, open_choice
from app.agent.gateway.memory import load_shortlist, load_subjects, own_words
from app.agent.gateway.ports import AgentRuntime, ChoiceStore, SubjectStore
from app.agent.gateway.shadow import ON, ShadowClassifier
from app.agent.gateway.usage_log import CLARIFIED, FIXED_REPLY
from app.agent.intent.scores import STANDALONE
from app.agent.intent.decision import IntentResult
from app.agent.profiles.version import code_version
from app.agent.intent.glossary import names_a_published_word
from app.agent.orchestration.agents import ASK_AGENTS
from app.agent.orchestration.run_plan import (
    ANSWER,
    ASK,
    CANNOT_YET,
    DECLINE,
    DRAWING_GROUP,
    SHORT_REPLY,
    RunSpec,
    plan_run,
    tool_plan_of,
)
from app.agent.runtime.trace import RunTrace

OFF_TOPIC, NO_PERMISSION = "off_topic", "no_permission"
#: the trace events that say how a routed run was planned and what it carried
PLAN, CONTEXT = "plan", "context"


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
    choice_store: ChoiceStore | None = None,
) -> Routed:
    """The request as it should run, or the fixed reply that ends it.

    (mode off or shadow) -> the request, context and earlier turns unchanged ;
    (mode on, a lookup) -> the request with its plan, on the fast tier, no earlier turn ;
    (mode on, off topic) -> a declined result, the runtime never runs
    """
    if classifier is None or run_settings.classifier_mode != ON:
        return Routed(context, request, prior_turns)
    # A pressed button of a clarification card continues its own question: nothing is
    # classified again, and today's access decides whether the subject may still be used.
    if request.resumed_choice is not None:
        return await _resumed(runtime, context, request, run_settings, trace, subject_store)
    # A new message closes whatever card was open, so an old button can no longer act.
    await close_open(choice_store, request)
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
        names_published_metric=_names_metric(request),
    )
    if spec.outcome == ASK:
        _record_plan(trace, spec)
        return await _asked(intent, context, request, trace, listed, choice_store)
    if spec.outcome != ANSWER:
        _record_plan(trace, spec)
        return _fixed_for(spec, runtime, context, request, trace)
    subject = listed.subject(spec.focus) if spec.focus else None
    return _planned(spec, subject, runtime, context, request, run_settings, trace,
                    chosen_by="classifier")


def _planned(
    spec: RunSpec, subject: FocusSubject | None, runtime: AgentRuntime,
    context: ExecutionContext, request: AgentRequest, run_settings: RunSettings, trace: RunTrace,
    *, chosen_by: str,
) -> Routed:
    """The request as the runtime answers it, or the access refusal. The plan and the carried
    subject are written on the trace, as fields, so a run can be read afterwards.

    (a lookup that refers to subject s7) -> the request with its tools, tier and the subject
    as a data note, and no earlier turn ; (/create-user without the permission) -> refusal
    """
    # Step 1: Hand the plan to the run: the tools it may be shown, the tier, and the one
    # subject it refers to. Earlier turns are left out on purpose.
    text = request.text if subject is None else f"{request.text}\n\n{subject_note(subject)}"
    planned = replace(request, tool_plan=tool_plan_of(spec), tier=spec.tier, text=text)
    # Step 2: Say "you may not do that" before any answer model runs, when what was asked
    # for is exactly what the person's permissions took away.
    shown, withheld = runtime.shown_tools(planned)
    is_refused = _is_refused(spec, shown, withheld)
    _record_plan(trace, spec, shown=shown, withheld=withheld,
                 outcome=NO_PERMISSION if is_refused else None)
    if is_refused:
        return _fixed(context, request, trace, replies.NO_PERMISSION,
                      stop_reason="declined", declined=NO_PERMISSION)
    if subject is not None:
        trace.record_event(CONTEXT, json.dumps({
            "subject": subject.id, "source": chosen_by,
            "fields": summary_of(subject, context.started_at),
        }))
    return Routed(with_tier(context, planned, run_settings), planned, ())


def _record_plan(
    trace: RunTrace, spec: RunSpec, *, shown: Sequence[Any] = (), withheld: Sequence[str] = (),
    outcome: str | None = None,
) -> None:
    """Write the plan on the trace, so that a run says afterwards why it went the way it did.
    Names and groups only: no question, no answer, no figure.

    (a lookup for the Analyst) -> event "plan" {"outcome": "answer", "agent": "analyst",
    "tier": "fast", "tool_groups": [...], "tools_shown": [...], "tools_withheld": [...]}
    """
    trace.record_event(PLAN, json.dumps({
        "outcome": outcome or spec.outcome, "agent": spec.agent, "tier": spec.tier,
        "tool_groups": sorted(spec.tool_groups), "focus": spec.focus,
        "command_tool": spec.command_tool, "tools_shown": [tool.name for tool in shown],
        "tools_withheld": list(withheld),
        # a routed answer is sent the chosen subject only, never an earlier turn
        "earlier_turns_sent": 0,
    }, sort_keys=True))


def _names_metric(request: AgentRequest) -> bool:
    """Whether the question names a published metric covered at the person's site; only metric
    words count, an entity word ("site") serves nothing. Used on a fresh question and on both
    resume paths of a clarification card (fifth review of Gate 2 step M)."""
    return names_a_published_word(request.text, {"metrics": request.glossary.get("metrics", ())})


async def _resumed(
    runtime: AgentRuntime, context: ExecutionContext, request: AgentRequest,
    run_settings: RunSettings, trace: RunTrace, subject_store: SubjectStore | None,
) -> Routed:
    """The question of a claimed card, continued with the subject the person chose.

    (subject s1 chosen, still recallable) -> the planned request carrying s1, no classifier
    call ; (s1 covers a site the person lost since) -> "that choice is no longer available"
    """
    chosen_id = request.resumed_choice["subject_id"]
    decision = request.resumed_choice["decision"]
    # Step 0: "A new question" was pressed: the question is answered on its own, with no
    # earlier subject (chunk 404).
    if chosen_id == STANDALONE:
        spec = plan_run(intent_from(decision, STANDALONE),
                        is_presentation_on=DRAWING_GROUP in runtime.profile.namespaces,
                        command_tool=decision.get("command_tool"),
                        names_published_metric=_names_metric(request))
        return _planned(spec, None, runtime, context, request, run_settings, trace,
                        chosen_by=CLARIFICATION_ANSWER)
    # Step 1: Read the subject again under today's access, because the card was shown
    # earlier and the person's sites or company may have changed since.
    subject = next(
        (s for s in await load_subjects(subject_store, request) if s.id == chosen_id), None
    )
    if subject is None:
        return _fixed(context, request, trace, replies.CHOICE_GONE, outcome=CLARIFIED)
    # Step 2: The person picked this subject themselves, so every field of it is now known
    # by their own answer, which is as strong as their own words.
    chosen = replace(subject, sources=dict.fromkeys(subject.sources, CLARIFICATION_ANSWER))
    spec = plan_run(
        intent_from(decision, chosen_id),
        is_presentation_on=DRAWING_GROUP in runtime.profile.namespaces,
        command_tool=decision.get("command_tool"),
        names_published_metric=_names_metric(request),
    )
    return _planned(spec, chosen, runtime, context, request, run_settings, trace,
                    chosen_by=CLARIFICATION_ANSWER)


async def _asked(
    intent: IntentResult, context: ExecutionContext, request: AgentRequest, trace: RunTrace,
    listed: Shortlist, choice_store: ChoiceStore | None,
) -> Routed:
    """The reply to an unclear subject: a card when one can be saved, else the question in
    words, and never a second card for the same unclear point.

    (two subjects, a first ask) -> "Which of these do you mean?" with a card, each subject
    as words ("Route 14 - 17 Dec") ;
    (the typed reply to a card, still unclear) -> a plain request to say it in full ;
    (points back, nothing saved) -> the same plain request
    """
    # The person reads each subject as a phrase; the lines of fields are the classifier's.
    # Only subjects a person can recognise are offered; a vague one stays with the classifier
    # (chunk 404). "A new question" is always a choice, so the person is never forced onto one.
    lines = list(listed.labels(intent.clarify_options, context.started_at).values())
    # The person is asked which subject they mean at most once per question.
    if not lines or request.is_clarification_reply:
        return _fixed(context, request, trace, replies.REPHRASE, outcome=CLARIFIED)
    block = await open_choice(choice_store, context, request, intent, listed, own_words(request))
    return _fixed(context, request, trace, replies.which_one([*lines, replies.NEW_QUESTION]),
                  outcome=CLARIFIED,
                  blocks=() if block is None else (block,))


def _is_refused(spec: RunSpec, shown: Sequence[Any], withheld: Sequence[str]) -> bool:
    """Whether the person's permissions took away the very thing this request is for. A hidden
    tool the request does not need never refuses it.

    (/create-user, its tool withheld) -> True ; (an action with no tool that writes left) ->
    True ; (a figure asked by someone who may not manage users) -> False
    """
    if spec.command_tool is not None:
        return spec.command_tool in withheld
    agent = ASK_AGENTS.get(spec.agent)
    if not agent.can_write:
        return False
    return bool(withheld) and not any(tool.namespace in agent.write_groups for tool in shown)


def _fixed_for(
    spec: RunSpec, runtime: AgentRuntime, context: ExecutionContext, request: AgentRequest,
    trace: RunTrace,
) -> Routed:
    """The fixed reply of a plan that neither answers nor asks.

    (decline) -> the profile's own decline text ; (short reply) -> the greeting ;
    (cannot yet) -> the cannot-yet text
    """
    if spec.outcome == DECLINE:
        return _fixed(context, request, trace, runtime.profile.decline,
                      stop_reason="declined", declined=OFF_TOPIC)
    if spec.outcome == SHORT_REPLY:
        return _fixed(context, request, trace, replies.GREETING, outcome=FIXED_REPLY)
    assert spec.outcome == CANNOT_YET, spec.outcome
    return _fixed(context, request, trace, replies.CANNOT_YET, outcome=FIXED_REPLY)


def _fixed(
    context: ExecutionContext, request: AgentRequest, trace: RunTrace, text: str, *,
    stop_reason: Any = "end_turn", declined: str | None = None, outcome: str | None = None,
    blocks: tuple = (),
) -> Routed:
    """A reply written by code: no answer model, no tool, and a trace that still holds the
    classifier's call and its event.

    ("I can't do that yet...", outcome="fixed_reply") -> Routed(fixed=AgentResult(...))
    """
    result = AgentResult(
        answer=text, stop_reason=stop_reason, model=context.model.name, declined=declined,
        request_id=context.request_id, trace_id=context.trace_id, code_version=code_version(),
        usage=trace.usage, outcome=outcome, blocks=blocks,
    )
    return Routed(context, request, (), fixed=replace(result, trace=trace.finish(context, request, result)))
