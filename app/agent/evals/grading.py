"""Compares a classifier's decisions with their labels and adds the errors up.

`grade` judges one case, `summarise` turns the grades into counts with the number of cases
each count was measured on, and `gate_misses` names every release limit a summary fails. The
errors are the ones that hurt a person: a warehouse question declined, work sent to a weaker
model than it needs, a needed tool group left out, the wrong earlier subject carried over.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable, Mapping, Sequence

from app.agent.evals.cases import EvalCase
from app.agent.intent.decision import AMBIGUOUS, IN_SCOPE, IntentResult, Thresholds, decide
from app.agent.intent.scores import STANDALONE, ClassifierScores
from app.agent.orchestration.tiers import tier_for_work, tier_rank

#: the share of cases each harmful error must stay under before routing is switched on
RELEASE_LIMITS: Mapping[str, float] = {
    "failures": 0.02,
    "wrongly_stopped": 0.02,
    "under_routed": 0.02,
    "missed_capability": 0.02,
    "wrong_carryover": 0.02,
}


@dataclass(frozen=True, slots=True)
class Grade:
    """One case judged. A `..._judged` flag says whether the case counts for that question:
    a declined message has no work to judge, a failed reply is judged on nothing."""

    case_id: str
    is_failure: bool = False
    is_expected_in_scope: bool = False
    is_scope_right: bool = False
    is_wrongly_stopped: bool = False
    is_work_judged: bool = False
    is_work_right: bool = False
    is_under_routed: bool = False
    is_over_routed: bool = False
    is_capability_judged: bool = False
    has_missed_capability: bool = False
    offered: int = 0
    is_focus_judged: bool = False
    is_focus_right: bool = False
    is_wrong_carryover: bool = False
    is_question_expected: bool = False
    is_unneeded_question: bool = False
    is_missed_question: bool = False
    is_unsupported_expected: bool = False
    is_false_unsupported: bool = False
    is_missed_unsupported: bool = False


def grade(case: EvalCase, intent: IntentResult | None) -> Grade:
    """One decision judged against its label; `None` is a classifier failure.

    (label diagnosis, decided analysis) -> under-routed ;
    (label lookup, decided unknown) -> over-routed, never under-routed ;
    (label in_scope, decided out_of_scope) -> wrongly stopped, work and focus not judged
    """
    is_expected_in_scope = case.scope == IN_SCOPE
    if intent is None:
        return Grade(case.id, is_failure=True, is_expected_in_scope=is_expected_in_scope)
    # Step 1: Judge work, tools and focus only when both the label and the decision say
    # "answer this", because a declined message never reaches a model, a tool or a subject.
    is_answered = is_expected_in_scope and intent.scope == IN_SCOPE
    is_work_judged = is_answered and case.work is not None
    needed = tier_rank(tier_for_work(case.work)) if is_work_judged else 0
    given = tier_rank(tier_for_work(intent.work)) if is_work_judged else 0
    carried = intent.focus not in (STANDALONE, AMBIGUOUS)
    return Grade(
        case.id,
        is_expected_in_scope=is_expected_in_scope,
        is_scope_right=intent.scope == case.scope,
        is_wrongly_stopped=is_expected_in_scope and intent.scope != IN_SCOPE,
        is_work_judged=is_work_judged,
        is_work_right=is_work_judged and intent.work == case.work,
        is_under_routed=given < needed,
        is_over_routed=given > needed,
        is_capability_judged=is_answered and bool(case.needs),
        has_missed_capability=is_answered and not case.needs <= intent.capabilities,
        offered=len(intent.capabilities) if is_answered else 0,
        is_focus_judged=is_answered,
        is_focus_right=is_answered and intent.focus == case.focus,
        is_wrong_carryover=is_answered and carried and intent.focus != case.focus,
        is_question_expected=is_answered and case.focus == AMBIGUOUS,
        is_unneeded_question=is_answered and intent.focus == AMBIGUOUS != case.focus,
        is_missed_question=is_answered and case.focus == AMBIGUOUS != intent.focus,
        is_unsupported_expected=is_answered and case.is_unsupported,
        is_false_unsupported=(
            is_answered and intent.is_unsupported_candidate and not case.is_unsupported
        ),
        is_missed_unsupported=(
            is_answered and case.is_unsupported and not intent.is_unsupported_candidate
        ),
    )


def grades_for(
    scored: Iterable[tuple[EvalCase, ClassifierScores | None]], thresholds: Thresholds
) -> list[Grade]:
    """Every scored case decided with these thresholds and judged; scores of None are failures.

    ([(case, scores), (case, None)], Thresholds()) -> [Grade(...), Grade(is_failure=True)]
    """
    return [
        grade(case, None if scores is None else decide(
            scores, thresholds, question=case.question, subjects=case.subjects))
        for case, scores in scored
    ]


def summarise(grades: Sequence[Grade]) -> dict[str, Any]:
    """The errors of a set of grades, each with the number of cases it was measured on.

    (4 grades, one failed reply) -> {"cases": 4, "failures": {"count": 1, "of": 4, "rate": 0.25},
    "under_routed": {"count": ..., "of": <cases whose work was judged>, "rate": ...}, ...}
    """
    answered = [g for g in grades if not g.is_failure]
    in_scope = [g for g in answered if g.is_expected_in_scope]
    work = [g for g in answered if g.is_work_judged]
    capability = [g for g in answered if g.is_capability_judged]
    focus = [g for g in answered if g.is_focus_judged]
    offered = sum(g.offered for g in focus)
    return {
        "cases": len(grades),
        "failures": _share(sum(g.is_failure for g in grades), len(grades)),
        "scope_right": _share(sum(g.is_scope_right for g in answered), len(answered)),
        "wrongly_stopped": _share(sum(g.is_wrongly_stopped for g in in_scope), len(in_scope)),
        "work_right": _share(sum(g.is_work_right for g in work), len(work)),
        "under_routed": _share(sum(g.is_under_routed for g in work), len(work)),
        "over_routed": _share(sum(g.is_over_routed for g in work), len(work)),
        "missed_capability": _share(
            sum(g.has_missed_capability for g in capability), len(capability)
        ),
        "offered_capabilities": {
            "total": offered, "of": len(focus),
            "mean": round(offered / len(focus), 2) if focus else None,
        },
        "focus_right": _share(sum(g.is_focus_right for g in focus), len(focus)),
        "wrong_carryover": _share(sum(g.is_wrong_carryover for g in focus), len(focus)),
        "unneeded_question": _share(sum(g.is_unneeded_question for g in focus), len(focus)),
        "missed_question": _share(
            sum(g.is_missed_question for g in focus), sum(g.is_question_expected for g in focus)
        ),
        "false_unsupported": _share(sum(g.is_false_unsupported for g in focus), len(focus)),
        "missed_unsupported": _share(
            sum(g.is_missed_unsupported for g in focus),
            sum(g.is_unsupported_expected for g in focus),
        ),
    }


def gate_misses(
    summary: Mapping[str, Any], limits: Mapping[str, float] = RELEASE_LIMITS
) -> list[str]:
    """Every release limit the summary fails, as sentences; empty when routing may be switched on.

    (under_routed 1 of 40) -> ["under_routed: 1 of 40 (2.5%) is not under the limit of 2.0%"] ;
    (a metric measured on no case) -> ["under_routed: no sample"], nothing unmeasured passes
    """
    misses = []
    for name, limit in limits.items():
        share = summary[name]
        if not share["of"]:
            misses.append(f"{name}: no sample")
        elif share["rate"] >= limit:
            misses.append(
                f"{name}: {share['count']} of {share['of']} ({share['rate']:.1%}) "
                f"is not under the limit of {limit:.1%}"
            )
    return misses


def _share(count: int, of: int) -> dict[str, Any]:
    """A count with what it was measured on.

    >>> _share(1, 3)
    {'count': 1, 'of': 3, 'rate': 0.3333}
    >>> _share(0, 0)
    {'count': 0, 'of': 0, 'rate': None}
    """
    return {"count": count, "of": of, "rate": round(count / of, 4) if of else None}
