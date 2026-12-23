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
from datetime import datetime, timezone
from typing import Sequence

from app.agent.orchestration.run_plan import METRICS_TOOL

#: the tool's refusal reasons in words a person reads
REASONS = {
    "read_at_different_moments": "the delivery figures for that site and period were read at "
                                 "different moments; ask again",
    "no_coverage": "no published source covers that site and period",
    "no_published_metric": "it is not a published metric",
    "not_in_scope": "that site is not one of yours",
    "site_mismatch": "it is asked for another site than the one selected",
    "all_sites_not_supported": "it is served for one selected site, not All sites",
    "category_closed": "that data is not in your scope",
    "closed_scope": "nothing can be read in this scope",
    "bad_window": "the period must be whole days, at most 92",
    "source_unavailable": "its source cannot answer right now",
    "source_no_history": "its source has no history for that period",
    "future_window": "that period has not started yet",
    "scope_not_narrowed": "the request was not limited to the selected site",
    "scope_mismatch": "the request is not the scope it was made for",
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
    # Step 1: Read each call's result; a refusal keeps only its fixed reason, never the model's
    # own arguments, which could carry a figure ("yesterday (99.9% estimate)")
    results = [_result(call) for call in metric_calls]
    # Step 1b: Two delivery figures of one site and period must rest on the same deliveries,
    # or one read saw a delivery close that the other did not: neither is shown (review of
    # chunk 422)
    for index in _read_at_different_moments(metric_calls):
        results[index] = (False, REASONS["read_at_different_moments"])
    served = [line for is_served, line in results if is_served]
    failed = [reason for is_served, reason in results if not is_served]
    refused = list(dict.fromkeys(failed))
    if not served:
        return "That figure is not available: " + "; ".join(refused) + ".", True
    # Step 2: Show every served figure, then name what was refused, so that a partial answer
    # never reads as complete
    if refused:
        noun = "One request was" if len(failed) == 1 else f"{len(failed)} requests were"
        served.append(f"{noun} not available: " + "; ".join(refused) + ".")
    return "\n".join(served), False


def _result(call: dict) -> tuple[bool, str]:
    """One call as (served, its line) or (refused, its fixed reason), written only from the
    tool's validated result. (0.912 for BRI on 20 Dec) -> (True, "Fill rate at BRI, 2026-12-20:
    91.2% (source wms, mapping v1, metric v1)") ; (refused) -> (False, "no published source
    covers that site and period") """
    try:
        out = json.loads(str(call.get("result", "")))
    except ValueError:
        out = {"unsupported": "source_unavailable"}
    if not isinstance(out, dict) or "error" in out or "value" not in out:
        return False, REASONS.get(out.get("unsupported", "") if isinstance(out, dict) else "",
                                  "the metric could not be read")
    metric, window, source = out["metric"], out["window"], out["source"]
    period = _period({"start": window["from"], "end": window["to"]})
    # telemetry is cut at a read limit; pick lines lack an expected quantity (review of 423)
    is_telemetry = "has_data" in (out.get("evidence") or {})
    note = "" if out.get("is_complete", True) else (
        "; the telemetry read was cut at its limit" if is_telemetry
        else "; some lines had no expected quantity")
    # deliveries the board lost sight of are counted beside the figure, never in it (chunk 422)
    unknown = (out.get("evidence") or {}).get("unknown")
    has_unknown = isinstance(unknown, int) and not isinstance(unknown, bool) and unknown > 0
    value = _value(out["value"], metric["unit"])
    # a data space with no handheld telemetry has no figure, never a zero (chunk 423)
    if (out.get("evidence") or {}).get("has_data") is False and out["value"] is None:
        value = "no figure: no handheld telemetry yet"
    if has_unknown:
        value = (f"no figure: {unknown} unknown, none judged" if out["value"] is None
                 else f"{value}, {unknown} unknown left out")
    return True, (f"{metric['name']} at {out['site']}, {period}: "
                  f"{value} (source {source['key']}, "
                  f"mapping v{source['mapping_version']}, metric v{metric['version']}"
                  f"{_read_by(source)}{note})")


#: the counts two delivery figures of one site and period must share (chunk 422)
DELIVERY_COUNTS = ("fine", "held", "missed", "unknown")


def _read_at_different_moments(calls: Sequence[dict]) -> list[int]:
    """The calls whose delivery figure disagrees in its counts with another of the same site and
    period.

    (on time over fine 9, went over fine 10, both BRI 21 Dec) -> [0, 1] ; (both fine 9) -> []
    """
    by_period: dict[tuple, dict[tuple, list[int]]] = {}
    for index, call in enumerate(calls):
        try:
            out = json.loads(str(call.get("result", "")))
        except ValueError:
            continue
        evidence = out.get("evidence") if isinstance(out, dict) else None
        if not isinstance(evidence, dict) or "value" not in out or not all(
                key in evidence for key in DELIVERY_COUNTS):
            continue
        window = out.get("window") or {}
        period = (out.get("site"), window.get("from"), window.get("to"))
        counts = tuple(evidence[key] for key in DELIVERY_COUNTS)
        by_period.setdefault(period, {}).setdefault(counts, []).append(index)
    return sorted(index for seen in by_period.values() if len(seen) > 1
                  for indexes in seen.values() for index in indexes)


def _read_by(source: dict) -> str:
    """The adapter and the data's time, when the result names them (chunk 414).

    >>> _read_by({"adapter": "partner:lines", "adapter_version": "lines.1",
    ...           "fresh_at": "2026-12-22T06:00:00+00:00"})
    ', read by partner:lines lines.1, data as of 2026-12-22 06:00 UTC'
    >>> _read_by({})
    ''
    """
    text = ""
    if source.get("adapter"):
        text += f", read by {source['adapter']} {source.get('adapter_version', '')}".rstrip()
    # the source's own watermark is the data's age; a source without one only says when it was
    # read, never "data as of" (first review of step N)
    if source.get("fresh_at"):
        at = datetime.fromisoformat(source["fresh_at"]).astimezone(timezone.utc)
        text += f", data as of {at:%Y-%m-%d %H:%M} UTC"
    elif source.get("read_at"):
        at = datetime.fromisoformat(source["read_at"]).astimezone(timezone.utc)
        text += f", read at {at:%Y-%m-%d %H:%M} UTC"
    return text


def _period(args: dict) -> str:
    start, end = args.get("start", "?"), args.get("end", "?")
    return start if start == end else f"{start} to {end}"


def format_value(value, unit: str) -> str:
    """A figure as a person reads it (shared with the weekly review's brief)."""
    return _value(value, unit)


def _value(value, unit: str) -> str:
    """A figure as a person reads it: a share as a percentage, "100%" only when exact.

    >>> _value(0.912, "share"), _value(0.99996, "share of lines"), _value(1, "share")
    ('91.2%', '>99.9%', '100%')
    >>> _value(7, "lines"), _value(1234567, "lines")
    ('7', '1,234,567')
    >>> _value({"EA": "2", "KG": "3"}, "units per kind"), _value({}, "units per kind")
    ('2 EA, 3 KG', 'none')
    """
    if value is None:
        return "no figure (nothing to count in that period)"
    # quantities of different kinds are listed side by side, never added (chunk 419)
    if isinstance(value, dict):
        return ", ".join(f"{quantity} {unit}" for unit, quantity in sorted(value.items())) \
            or "none"
    if unit.startswith("share"):
        percent = round(float(value) * 1000) / 10
        if percent >= 100 and float(value) < 1:
            return ">99.9%"
        # 0% only for exactly nothing (sixth review of step N)
        if percent <= 0 and float(value) > 0:
            return "<0.1%"
        return f"{percent:g}%"
    # an exact count is written in full, never rounded ("1,234,567", not "1.23457e+06")
    if isinstance(value, int) or (isinstance(value, float) and value.is_integer()):
        return f"{int(value):,}"
    return str(value)
