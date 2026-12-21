"""Whether the telemetry of a period is complete: the check before routing is switched on.

The design's release rule (chunk F): over the shadow period every request has a usage event
with an outcome, and every run that called the classifier has what it decided on its trace.
`coverage` answers that from ids, outcomes and event kinds alone; it is handed no question and
no answer. `scripts/check_telemetry_coverage.py` reads the rows and prints the result.
"""

from __future__ import annotations

import json
from collections import Counter
from typing import Any, Iterable, Mapping

OUTCOMES = frozenset({"answered", "clarified", "declined", "fixed_reply", "withheld", "failed"})
CLASSIFY = "ask.classify"
MAX_NAMED = 20  # how many ids of each kind a report lists


def coverage(
    *, request_ids: Iterable[str], usage: Iterable[Mapping[str, Any]],
    traces: Iterable[Mapping[str, Any]],
) -> dict[str, Any]:
    """What is missing from a period's telemetry, and whether nothing is.

    (3 requests, 3 usage events with known outcomes, 2 classifier traces with scores) ->
    {"is_complete": True, "requests": 3, "requests_with_usage": 3, ...} ;
    (a request with no usage event) -> is_complete False, missing_usage [its id] ;
    (a classifier trace with neither scores nor a recorded failure) -> missing_scores [its
    trace id] ; (an empty period) -> is_complete False, because nothing was proven
    """
    usage, traces = list(usage), list(traces)
    # Step 1: A request is anything a channel or a trace knows of, so that a run whose usage
    # event was lost is still counted as a request that should have had one.
    requests = set(request_ids) | {trace["request_id"] for trace in traces}
    runs_of = Counter(row["request_id"] for row in usage)
    missing_usage = sorted(requests - set(runs_of))
    bad_outcome = sorted(row["run_id"] for row in usage if row.get("outcome") not in OUTCOMES)
    # Step 2: A classifier run must have left its decision, because the switch-on decision
    # is made from those scores; a recorded failure is a decision too.
    classified = [trace for trace in traces if _called_classifier(trace)]
    failures = [trace for trace in classified if _has_event(trace, "classifier_failed")]
    missing_scores = sorted(
        trace["trace_id"] for trace in classified
        if not _has_scores(trace) and not _has_event(trace, "classifier_failed"))
    return {
        "is_complete": bool(requests) and not (missing_usage or bad_outcome or missing_scores),
        "requests": len(requests),
        "requests_with_usage": len(requests & set(runs_of)),
        "runs": len(usage),
        "retried_requests": sum(1 for count in runs_of.values() if count > 1),
        "by_outcome": dict(sorted(Counter(
            row["outcome"] for row in usage if row.get("outcome") in OUTCOMES).items())),
        "classifier_runs": len(classified),
        "classifier_runs_with_scores": len(classified) - len(missing_scores) - len(failures),
        "classifier_failures": len(failures),
        "missing_usage": missing_usage,
        "bad_outcome": bad_outcome,
        "missing_scores": missing_scores,
    }


def _called_classifier(trace: Mapping[str, Any]) -> bool:
    return any(call.get("purpose") == CLASSIFY for call in trace.get("model_calls") or ())


def _has_event(trace: Mapping[str, Any], kind: str) -> bool:
    return any(event.get("kind") == kind for event in trace.get("events") or ())


def _has_scores(trace: Mapping[str, Any]) -> bool:
    """Whether the trace holds an intent event with the classifier's scores in it.

    (events [{"kind": "intent", "detail": '{"scores": {...}}'}]) -> True ;
    (an intent event without scores, or one that is not JSON) -> False
    """
    for event in trace.get("events") or ():
        if event.get("kind") != "intent":
            continue
        try:
            detail = json.loads(event.get("detail") or "")
        except ValueError:
            continue
        if isinstance(detail, dict) and "scores" in detail:
            return True
    return False
