"""Picks the thresholds for one classifier model from its scores on the tuning cases.

A 0.8 from one model does not mean a 0.8 from another, so every model gets its own numbers.
The thresholds are chosen in five independent groups. Each group tries a short list of values,
most careful first, and keeps the one with the fewest harmful errors; among equals the careful
one wins, so a value is only relaxed when the tuning cases show it costs nothing. The result
must then be measured on cases the tuning never saw (`grades_for` on the test split).
"""

from __future__ import annotations

from dataclasses import replace
from itertools import product
from typing import Any, Callable, Iterable, Mapping, Sequence

from app.agent.evals.cases import EvalCase
from app.agent.evals.grading import grades_for, summarise
from app.agent.intent.decision import Thresholds
from app.agent.intent.scores import WORK_KINDS, ClassifierScores

Scored = Sequence[tuple[EvalCase, ClassifierScores | None]]
Cost = Callable[[Mapping[str, Any]], tuple]

# each list runs from the most careful value to the least
_STOP = (0.95, 0.90, 0.80, 0.70, 0.60)  # how sure before a message is declined or refused
_WORK = (0.90, 0.80, 0.70, 0.60, 0.50)  # below it the work is "unknown": the strong tier
_EXCLUDE = (0.05, 0.10, 0.15, 0.20, 0.30)  # below it a tool group is left out
_MARGIN = (0.30, 0.25, 0.20, 0.15, 0.10, 0.05)  # closer than this and the person is asked
_CARRY = (0.70, 0.60, 0.50, 0.40)  # the least a subject must score to be carried
_POINTS_BACK = (0.40, 0.50, 0.60, 0.70, 0.80)  # above it a weak subject becomes a question


def tune(scored: Scored, *, version: str, base: Thresholds | None = None) -> Thresholds:
    """The thresholds with the fewest harmful errors on these scored cases, named `version`.

    (a model that says lookup at 0.65 for a diagnosis and at 0.85 when right) -> work["lookup"]
    0.8: the weak guess goes to the strong tier, the sure one stays ;
    (no cases) -> the most careful value of every group
    """
    thresholds = replace(base or Thresholds(), version=version)
    # Step 1: Scope first, because every later group is judged only on messages that are let
    # through, and a wrong decline hides whatever else is wrong with the message.
    thresholds = _best(
        scored, thresholds,
        ({"out_of_scope": stop, "meta": meta} for stop, meta in product(_STOP, _STOP)),
        lambda s: (s["wrongly_stopped"]["count"], -s["scope_right"]["count"]),
    )
    # Step 2: Work next: no under-routing at any price, then as many exact matches as possible,
    # otherwise the safest choice would send every question to the strong tier.
    thresholds = _best(
        scored, thresholds,
        ({"work": dict(zip(WORK_KINDS, values))} for values in product(_WORK, repeat=len(WORK_KINDS))),
        lambda s: (s["under_routed"]["count"], -s["work_right"]["count"]),
    )
    # Step 3: Tool groups before the unsupported flag, because that flag is only raised when
    # no tool group is left.
    thresholds = _best(
        scored, thresholds,
        ({"capability_exclude": value} for value in _EXCLUDE),
        lambda s: (s["missed_capability"]["count"], s["offered_capabilities"]["total"]),
    )
    thresholds = _best(
        scored, thresholds,
        ({"unsupported": value} for value in _STOP),
        lambda s: (s["false_unsupported"]["count"], s["missed_unsupported"]["count"]),
    )
    # Step 4: Focus last and on its own: a wrong subject carried over is worse than a question
    # not asked, which is worse than a question asked without need.
    return _best(
        scored, thresholds,
        (
            {"focus_margin": margin, "focus_min": carry, "has_reference": points_back}
            for margin, carry, points_back in product(_MARGIN, _CARRY, _POINTS_BACK)
        ),
        lambda s: (
            s["wrong_carryover"]["count"], s["missed_question"]["count"],
            s["unneeded_question"]["count"],
        ),
    )


def _best(
    scored: Scored, thresholds: Thresholds, candidates: Iterable[Mapping[str, Any]], cost: Cost
) -> Thresholds:
    """`thresholds` with the candidate values that cost least; the first of equals wins.

    (candidates [{"unsupported": 0.95}, {"unsupported": 0.6}], both without errors) ->
    unsupported 0.95, the careful one
    """
    options = [replace(thresholds, **values) for values in candidates]
    return min(options, key=lambda option: cost(summarise(grades_for(scored, option))))
