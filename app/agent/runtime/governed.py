"""A governed figure is shown only when the metrics tool served it (fifth review of Gate 2 step M).

A question naming a published metric is planned with the metrics tool alone (`run_plan`). If no
call of it succeeded, the answer may not state a figure: percentages skip the ordinary grounding
check, so "Fill rate was 91.2%" could otherwise follow a refusal. The person is shown the tool's
refusal in plain words instead.
"""

from __future__ import annotations

import json
import re
from typing import Sequence

from app.agent.orchestration.run_plan import METRICS_TOOL

_FIGURE = re.compile(r"\d")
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


def governed_answer(answer: str, calls: Sequence[dict]) -> tuple[str, bool]:
    """The answer to show for a metric run, and whether its figures were withheld.

    ("Fill rate was 91.2%.", [get_metric refused no_coverage]) -> ("That figure is not
    available: no published source covers that site and period.", True) ;
    (the same answer, a successful get_metric) -> unchanged, False ; (no figure) -> unchanged
    """
    metric_calls = [c for c in calls if c.get("tool") == METRICS_TOOL]
    served = [c for c in metric_calls
              if not str(c.get("result", "")).lstrip().startswith('{"error"')]
    if served or not _FIGURE.search(answer):
        return answer, False
    reason = _reason(metric_calls[-1]) if metric_calls else "the metric was not read"
    return f"That figure is not available: {reason}.", True


def _reason(call: dict) -> str:
    """The refusal of one call in words. (no_coverage) -> "no published source covers ..." """
    try:
        unsupported = json.loads(str(call.get("result", ""))).get("unsupported", "")
    except (ValueError, AttributeError):
        unsupported = ""
    return REASONS.get(unsupported, "the metric could not be read")
