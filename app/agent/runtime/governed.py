"""A governed figure is written from the metrics tool's result, never from the model's draft
(fifth and sixth reviews of Gate 2 step M).

A question naming a published metric is planned with the metrics tool alone (`run_plan`). Its
answer is then not the model's prose: a draft can report a result for the wrong day, a different
value, or "zero" after a refusal, and percentages skip the ordinary grounding check. The answer
is written by code from the structured results, one line per call, each with its own metric,
site, window, source and versions; a refusal is written as the refusal, whatever the draft says.
"""

from __future__ import annotations

import json
from typing import Sequence

from app.agent.orchestration.run_plan import METRICS_TOOL

#: the tool's refusal reasons in words a person reads
REASONS = {
    "no_coverage": "no published source covers that site and period",
    "no_published_metric": "it is not a published metric",
    "not_in_scope": "that site is not one of yours",
    "site_mismatch": "it is asked for another site than the one selected",
    "all_sites_not_supported": "it is served for one selected site, not All sites",
    "category_closed": "that data is not in your scope",
    "closed_scope": "nothing can be read in this scope",
    "bad_window": "the period must be whole days, at most 92",
    "source_unavailable": "its source cannot answer right now",
    "ambiguous_precedence": "two sources claim it equally, which needs fixing by a data owner",
}


#: the reply when no metrics-tool call was made: no figure and no prose of the model's is shown
NOT_READ = "That figure is not available: the metric was not read."


def is_governed(plan) -> bool:
    """Whether a run's plan is a metric question, answered from the metrics tool's results only."""
    return plan is not None and plan.command_tool == METRICS_TOOL


def governed_answer(answer: str, calls: Sequence[dict]) -> tuple[str, bool]:
    """The answer of a metric run written from its results, and whether no figure could be given.

    (draft "21 Dec was 91.2%", [result for 20 Dec 0.912, refusal for 21 Dec]) ->
    ("Fill rate at BRI, 2026-12-20: 91.2% (...)\\nfill rate, 2026-12-21: not available: ...",
    False) ; (no metrics-tool call, whatever the draft) -> (NOT_READ, True)
    """
    metric_calls = [c for c in calls if (c.get("tool") or c.get("name")) == METRICS_TOOL]
    if not metric_calls:
        # no call at all: the model's prose is never shown, with or without a figure ("zero")
        return NOT_READ, True
    lines = [_line(call) for call in metric_calls]
    if all(" not available: " in line for line in lines):
        return "That figure is not available: " + "; ".join(
            line.split(" not available: ", 1)[1] for line in lines) + ".", True
    return "\n".join(lines), False


def _line(call: dict) -> str:
    """One call's result as a line. (0.912 for BRI on 20 Dec) -> "Fill rate at BRI, 2026-12-20:
    91.2% (source wms, mapping v1, metric v1)" ; (refused) -> "fill rate, 2026-12-21: not
    available: no published source covers that site and period" """
    args = call.get("input") or call.get("args") or {}
    try:
        out = json.loads(str(call.get("result", "")))
    except ValueError:
        out = {"unsupported": "source_unavailable"}
    if not isinstance(out, dict) or "error" in out or "value" not in out:
        reason = REASONS.get(out.get("unsupported", "") if isinstance(out, dict) else "",
                             "the metric could not be read")
        return f"{args.get('metric', 'the metric')}, {_period(args)}: not available: {reason}"
    metric, window, source = out["metric"], out["window"], out["source"]
    period = _period({"start": window["from"], "end": window["to"]})
    note = "" if out.get("is_complete", True) else "; some lines had no expected quantity"
    return (f"{metric['name']} at {out['site']}, {period}: {_value(out['value'], metric['unit'])} "
            f"(source {source['key']}, mapping v{source['mapping_version']}, "
            f"metric v{metric['version']}{note})")


def _period(args: dict) -> str:
    start, end = args.get("start", "?"), args.get("end", "?")
    return start if start == end else f"{start} to {end}"


def _value(value, unit: str) -> str:
    """A figure as a person reads it: a share as a percentage, "100%" only when exact.

    >>> _value(0.912, "share"), _value(0.99996, "share of lines"), _value(1, "share")
    ('91.2%', '>99.9%', '100%')
    >>> _value(7, "lines"), _value(1234567, "lines")
    ('7', '1,234,567')
    """
    if value is None:
        return "no figure (nothing to count in that period)"
    if unit.startswith("share"):
        percent = round(float(value) * 1000) / 10
        if percent >= 100 and float(value) < 1:
            return ">99.9%"
        return f"{percent:g}%"
    # an exact count is written in full, never rounded ("1,234,567", not "1.23457e+06")
    if isinstance(value, int) or (isinstance(value, float) and value.is_integer()):
        return f"{int(value):,}"
    return str(value)
