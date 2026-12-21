"""The entry every channel calls: snapshot, build the context once, admit, run, store, account,
and record the run in the usage log."""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import replace
from typing import Any, Callable, Mapping, Sequence

from app import log_context
from app.agent.contracts import AgentRequest, AgentResult, ExecutionContext, RunSettings
from app.agent.gateway.accounting import usage_rows
from app.agent.gateway.context import build_context, snapshot_settings
from app.agent.gateway.input_checks import input_refusal
from app.agent.gateway.memory import load_shortlist, remember_subject
from app.agent.gateway.ports import (
    Admission,
    AgentRuntime,
    ChoiceStore,
    SubjectStore,
    TraceStore,
    UsageLog,
    UsageStore,
)
from app.agent.gateway.routing import route
from app.agent.gateway.shadow import SHADOW, ShadowClassifier
from app.agent.gateway.usage_log import FIXED_REPLY, usage_event_row
from app.agent.profiles.version import code_version
from app.agent.router.failures import classify
from app.agent.runtime.trace import RunTrace, error_record

logger = logging.getLogger(__name__)

#: what the person reads when admission refuses the run, by the limit it would exceed
QUOTA_REFUSALS = {
    "tenant_in_flight": (
        "The assistant is busy answering other questions for your warehouse right now. "
        "Try again in a minute."
    ),
    "tenant_per_hour": (
        "Your warehouse has reached its hourly limit of questions. Try again later."
    ),
    "user_per_hour": "You have reached your hourly limit of questions. Try again later.",
}


async def run_request(
    request: AgentRequest,
    *,
    runtime: AgentRuntime,
    prior_turns: Sequence[dict] = (),
    run_settings: RunSettings | None = None,
    trace_store: TraceStore | None = None,
    admission: Admission | None = None,
    usage_store: UsageStore | None = None,
    usage_log: UsageLog | None = None,
    classifier: ShadowClassifier | None = None,
    subject_store: SubjectStore | None = None,
    choice_store: ChoiceStore | None = None,
    on_event: Callable[[str, dict], None] | None = None,
) -> AgentResult:
    """Run one request through the runtime under a context built here and nowhere else.

    (request, runtime, prior_turns) -> AgentResult, its trace stored and its calls accounted
    when the stores are given ; over a quota -> a declined result, the runtime never runs ;
    a runtime error -> an error row stored, the calls accounted, the slot released, then the
    error propagates to the channel
    """
    # Step 1: Snapshot settings if the channel did not, so that every value the run needs is
    # fixed before it starts and a settings change mid-run cannot reach it.
    run_settings = run_settings or snapshot_settings()
    # Step 2: Build the frozen context once, because a run that could rebuild it could also
    # change its own tenant or deadline.
    context = build_context(request, run_settings)
    started = time.monotonic()
    # Step 3: Bind the log context to the same ids the channel bound, so a direct caller is
    # covered too and every line of the run names the request and the tenant.
    with log_context.bind(request_id=context.request_id, tenant=context.tenant):
        # Step 4: Admit before any model call, because a refusal must cost nothing and the
        # counters must include this run before the next worker reads them.
        admitted = False
        if admission is not None:
            reason, admitted = await _admit(admission, context)
            if reason is not None:
                result = _refused(context, request, reason)
                await _store(trace_store, context, result.trace.as_row())
                # A refused request is still a request someone made, so it is counted, with
                # no model call behind it.
                await _record_usage(usage_log, context, request, RunTrace(), run_settings,
                                    result=result, started=started)
                return result
        # Step 4b: Run the input checks before any model, in every classifier mode, because a
        # message they reject must not reach the classifier either; the slot is given back.
        refused = input_refusal(context, request, runtime)
        if refused is not None:
            if admitted:
                await _release(admission, context)
            await _store(trace_store, context, refused.trace.as_row())
            await _record_usage(usage_log, context, request, RunTrace(), run_settings,
                                result=refused, started=started)
            return refused
        # Step 5: The gateway owns the collector, so a run that raised still has every tool
        # call and model call it made for the error row and the accounting; a channel that shows
        # progress listens to it (step 6).
        trace = RunTrace(listener=on_event)
        # Step 5a: In shadow mode the classifier scores the question while the answer is
        # being made, so that it is measured on real questions without delaying or changing
        # any of them; its event joins the trace once both have finished.
        observing = await _start_shadow(
            classifier, context, request, run_settings, trace, subject_store
        )
        try:
            try:
                # Step 5b: With the mode on, the classifier and the run plan decide here
                # whether a fixed reply ends the request or how the runtime answers it; with
                # the mode off or shadow this changes nothing.
                routed = await route(classifier, runtime, context, request, prior_turns,
                                     run_settings, trace, subject_store, choice_store)
                context = routed.context
                result = routed.fixed or await runtime.run(
                    context, routed.request, routed.prior_turns, trace=trace
                )
                result = await _with_shadow_event(observing, trace, result)
            except Exception as exc:
                await _with_shadow_event(observing, trace, None)
                # Step 6: A run that raised still leaves a row and its calls are accounted,
                # because the failed runs are the ones someone will look for and pay for; the
                # channel's own error handling is unchanged.
                logger.warning(
                    "agent.run_failed trace_id=%s kind=%s error=%s: %s",
                    context.trace_id,
                    classify(exc),
                    type(exc).__name__,
                    str(exc)[:200],
                )
                await _store(
                    trace_store, context, error_record(context, request, exc, trace).as_row()
                )
                await _account(usage_store, context, trace, run_settings)
                await _record_usage(usage_log, context, request, trace, run_settings,
                                    result=None, started=started)
                raise
        finally:
            # Step 7: Free the slot however the run ended, so a timeout or an exception can
            # never pin the tenant at its in-flight limit.
            if admitted:
                await _release(admission, context)
        usage = result.usage or {}
        logger.info(
            "agent.run profile=%s request_id=%s trace_id=%s profile_version=%s code_version=%s "
            "status=%s stop_reason=%s iterations=%d tokens=%d seconds=%.1f",
            context.profile,
            context.request_id,
            context.trace_id,
            result.profile_version,
            result.code_version,
            result.status,
            result.stop_reason,
            result.iterations,
            int(usage.get("input_tokens") or 0) + int(usage.get("output_tokens") or 0),
            time.monotonic() - started,
        )
        # Step 8: Store the redacted record and account the calls after the answer exists, so
        # neither can delay or change what the person gets.
        if result.trace is not None:
            await _store(trace_store, context, result.trace.as_row())
        await _account(usage_store, context, trace, run_settings)
        await _record_usage(usage_log, context, request, trace, run_settings,
                            result=result, started=started)
        # Step 9: Remember what the run was about, after everything the person waits for,
        # so that the next question of the conversation can refer back to it.
        await remember_subject(subject_store, context, request, result)
    return result


async def count_fixed_reply(
    request: AgentRequest,
    *,
    usage_log: UsageLog | None,
    run_settings: RunSettings | None = None,
) -> None:
    """Count a request a channel answered by a rule, before any model and outside a run:
    one usage record with the outcome "fixed_reply" and no model call. Never raises.

    (the request behind "what can I ask you?") -> one record: who, where, fixed_reply, no call ;
    (no log, or a log that fails) -> nothing, the reply is not affected
    """
    if usage_log is None:
        return
    run_settings = run_settings or snapshot_settings()
    context = build_context(request, run_settings)
    result = AgentResult(
        answer="", stop_reason="end_turn", model="", request_id=context.request_id,
        trace_id=context.trace_id, outcome=FIXED_REPLY,
    )
    await _record_usage(usage_log, context, request, RunTrace(), run_settings,
                        result=result, started=time.monotonic())


async def _admit(admission: Admission, context: ExecutionContext) -> tuple[str | None, bool]:
    """The limit the run would exceed and whether a slot was taken; a failing store lets it through.

    (under every limit) -> (None, True) ; (over the tenant hour) -> ("tenant_per_hour", False) ;
    (a raising store) -> (None, False) and one agent.admission_failed line
    """
    try:
        reason = await admission.admit(
            tenant=context.tenant,
            user_id=context.principal.object_id,
            trace_id=context.trace_id,
            deadline_at=context.deadline_at,
            now=context.started_at,
        )
    except Exception:  # noqa: BLE001 - quotas protect cost; an outage must not stop every answer
        logger.exception(
            "agent.admission_failed trace_id=%s tenant=%s", context.trace_id, context.tenant
        )
        return None, False
    if reason is not None:
        logger.warning(
            "agent.refused reason=%s tenant=%s user=%s trace_id=%s",
            reason,
            context.tenant,
            context.principal.object_id,
            context.trace_id,
        )
        return reason, False
    return None, True


async def _release(admission: Admission, context: ExecutionContext) -> None:
    """Give the run's quota slot back; a store that fails is logged, the row expires anyway.

    (acme's run r1 holds 1 of 4 slots) -> acme holds 0 ; (a raising store) -> one
    agent.release_failed line, the answer is still returned
    """
    try:
        await admission.release(tenant=context.tenant, trace_id=context.trace_id)
    except Exception:  # noqa: BLE001 - the row expires by its deadline anyway
        logger.exception(
            "agent.release_failed trace_id=%s tenant=%s", context.trace_id, context.tenant
        )


def _refused(context: ExecutionContext, request: AgentRequest, reason: str) -> AgentResult:
    """The declined result of a refused run, with its trace record, built without a profile.

    (acme over its hourly limit, reason "tenant_per_hour") -> AgentResult(stop_reason="declined",
    declined="quota_tenant_per_hour", answer=the fixed sentence for that limit), no model call
    """
    result = AgentResult(
        answer=QUOTA_REFUSALS[reason],
        stop_reason="declined",
        model=context.model.name,
        declined=f"quota_{reason}",
        request_id=context.request_id,
        trace_id=context.trace_id,
        code_version=code_version(),
    )
    return replace(result, trace=RunTrace().finish(context, request, result))


async def _store(
    trace_store: TraceStore | None, context: ExecutionContext, row: Mapping[str, Any]
) -> None:
    """Hand the row to the store; a store that fails is logged and never fails the run.

    (None, row) -> nothing ; (a raising store, row) -> one agent.trace_store_failed line
    """
    if trace_store is None:
        return
    try:
        await trace_store.save(row)
    except Exception:  # noqa: BLE001 - the answer must reach the person even when the store is down
        logger.exception(
            "agent.trace_store_failed trace_id=%s tenant=%s", context.trace_id, context.tenant
        )


async def _account(
    usage_store: UsageStore | None,
    context: ExecutionContext,
    trace: RunTrace,
    run_settings: RunSettings,
) -> None:
    """Add the run's calls to the usage store; a store that fails is logged, never fatal.

    (None, a trace) -> nothing ; (a store, a trace of 2 calls) -> one row per model added
    """
    if usage_store is None:
        return
    rows = usage_rows(trace, context, run_settings.prices)
    if not rows:
        return
    try:
        await usage_store.add(rows)
    except Exception:  # noqa: BLE001 - accounting must never cost the person their answer
        logger.exception(
            "agent.usage_store_failed trace_id=%s tenant=%s", context.trace_id, context.tenant
        )


async def _record_usage(
    usage_log: UsageLog | None,
    context: ExecutionContext,
    request: AgentRequest,
    trace: RunTrace,
    run_settings: RunSettings,
    *,
    result: AgentResult | None,
    started: float,
) -> None:
    """Hand the run's usage record to the log; a log that fails is logged, never fatal.

    (None, ...) -> nothing ; (a log, an answered run) -> one record with outcome "answered" ;
    (a raising log) -> one agent.usage_log_failed line, the answer is still returned
    """
    if usage_log is None:
        return
    row = usage_event_row(
        context, request, trace, run_settings.prices,
        result=result, latency_ms=int((time.monotonic() - started) * 1000),
    )
    try:
        await usage_log.record(row)
    except Exception:  # noqa: BLE001 - the usage log must never cost the person their answer
        logger.exception(
            "agent.usage_log_failed trace_id=%s tenant=%s", context.trace_id, context.tenant
        )


async def _start_shadow(
    classifier: ShadowClassifier | None,
    context: ExecutionContext,
    request: AgentRequest,
    run_settings: RunSettings,
    trace: RunTrace,
    subject_store: SubjectStore | None,
) -> asyncio.Task | None:
    """The classifier's observation as a task beside the run, or None when shadow mode is off.

    (mode "off", or no classifier given) -> None, the memory is not read ;
    (mode "shadow") -> a running task that was offered the conversation's earlier subjects
    """
    if classifier is None or run_settings.classifier_mode != SHADOW:
        return None
    # The earlier subjects are read before the task starts and before the answer's own model
    # call: one short indexed read, and only while the classifier is switched on.
    listed = await load_shortlist(subject_store, request, now=context.started_at)
    return asyncio.create_task(
        classifier.observe(context, request, run_settings, trace, subjects=listed.options)
    )


async def _with_shadow_event(
    observing: asyncio.Task | None, trace: RunTrace, result: AgentResult | None
) -> AgentResult | None:
    """Wait for the observation, record its event, and return the result with it in its trace.

    (no task) -> the result unchanged ; (a task that decided) -> the result, its trace's events
    ending with one "intent" event ; (the run raised, result None) -> None, the event is on
    the collector for the error row
    """
    if observing is None:
        return result
    # The observation is bounded by the classifier's own time limit and never raises, so
    # waiting here cannot hold an answer for longer than that limit.
    kind, detail = await observing
    trace.record_event(kind, detail)
    if result is None or result.trace is None:
        return result
    return replace(result, trace=replace(result.trace, events=tuple(dict(e) for e in trace.events)))
