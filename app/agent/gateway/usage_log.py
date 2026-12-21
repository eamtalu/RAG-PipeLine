"""The usage record of one run: who asked, what ran, how it ended and what it cost.

One record per run goes to the `UsageLog` port, whatever way the run ended. It names the request
(one per message from a person, also when an attempt is repeated), the run, the person and the
place, the task and tier, the outcome, and the model calls by provider, model and purpose.
It never holds the question, the answer or a tool result: those stay in the run's trace.
"""

from __future__ import annotations

from typing import Any, Mapping

from app.agent.contracts import AgentRequest, AgentResult, ExecutionContext, ModelPrice
from app.agent.gateway.accounting import cost_of
from app.agent.runtime.trace import RunTrace

#: how a request ended, for the person who asked
ANSWERED, CLARIFIED, DECLINED = "answered", "clarified", "declined"
FIXED_REPLY, WITHHELD, FAILED = "fixed_reply", "withheld", "failed"
OUTCOMES = (ANSWERED, CLARIFIED, DECLINED, FIXED_REPLY, WITHHELD, FAILED)
_OUTCOME_OF_STOP_REASON = {"declined": DECLINED, "withheld": WITHHELD, "timeout": FAILED}


def outcome_of(result: AgentResult | None) -> str:
    """How the run ended, from its result; no result means it raised.

    >>> outcome_of(AgentResult(answer="12", stop_reason="end_turn", model="m"))
    'answered'
    >>> outcome_of(AgentResult(answer="", stop_reason="withheld", model="m")), outcome_of(None)
    ('withheld', 'failed')
    """
    if result is None:
        return FAILED
    return _OUTCOME_OF_STOP_REASON.get(result.stop_reason, ANSWERED)


def usage_event_row(
    context: ExecutionContext,
    request: AgentRequest,
    trace: RunTrace,
    prices: Mapping[str, ModelPrice],
    *,
    result: AgentResult | None,
    latency_ms: int,
) -> dict[str, Any]:
    """The run's usage record as the plain row a log stores.

    (an answered run of 2 calls on one priced model) -> {"request_id", "run_id", "tenant",
    "user_id", ..., "outcome": "answered", "model_calls": [{..., "calls": 2, "cost_usd": 0.0014}],
    "cost_usd": 0.0014} ; (a run refused by a quota) -> outcome "declined", model_calls []
    """
    # Step 1: Price each provider and model once, so that the per-call lines and the run's
    # total can never disagree.
    model_calls = _model_calls(trace, prices, purpose=context.task)
    costs = [call["cost_usd"] for call in model_calls]
    access = request.access or {}
    return {
        "request_id": context.request_id,
        "run_id": context.trace_id,
        "parent_run_id": context.parent_run_id,
        "tenant": context.tenant,
        "user_id": context.principal.object_id,
        "role_code": access.get("role"),
        "site_id": request.site_id,
        "task": context.task,
        "agent": context.profile,
        "tier": context.tier,
        "started_at": context.started_at,
        "latency_ms": int(latency_ms),
        "outcome": outcome_of(result),
        "nudges": result.retries if result is not None else 0,
        "escalations": 0,
        "tool_rounds": result.iterations if result is not None else 0,
        "model_calls": model_calls,
        "input_tokens": sum(call["input_tokens"] for call in model_calls),
        "output_tokens": sum(call["output_tokens"] for call in model_calls),
        # Step 2: One unpriced model makes the run's cost unknown, because a partial sum
        # would read as a real total.
        "cost_usd": None if None in costs else float(sum(costs)),
    }


def _model_calls(
    trace: RunTrace, prices: Mapping[str, ModelPrice], *, purpose: str
) -> list[dict[str, Any]]:
    """The run's calls, one line per provider and model, each with what it was for and its cost.

    (2 calls on "ollama:x" for task "ask.answer") -> [{"provider": "ollama", "model": "ollama:x",
    "purpose": "ask.answer", "calls": 2, ...}] ; (no calls) -> []
    """
    usage = trace.usage
    if not usage:
        return []
    return [
        {
            "provider": row["provider"],
            "model": row["model"],
            "purpose": purpose,
            "calls": row["calls"],
            "failed_calls": row["failed_calls"],
            "input_tokens": row["input_tokens"],
            "output_tokens": row["output_tokens"],
            "cached_tokens": row["cached_tokens"],
            "cost_usd": cost_of(
                prices.get(row["model"]),
                input_tokens=row["input_tokens"],
                output_tokens=row["output_tokens"],
                cached_tokens=row["cached_tokens"],
            ),
        }
        for row in usage["by_model"]
    ]
