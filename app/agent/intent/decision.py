"""The decision: fixed thresholds turn checked scores into what the message is.

`decide` is a pure function: no model, no settings, no clock. The same scores and thresholds
always give the same `IntentResult`, which is what makes a route testable without a model.
Doubt only ever makes the result more careful: unclear work becomes "unknown" (the strongest
tier will answer), an uncertain capability stays offered, an unclear subject becomes a question.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Sequence, Mapping

from app.agent.intent.bare_follow_up import is_bare_follow_up
from app.agent.intent.classifier import SubjectOption
from app.agent.intent.topic_switch import is_new_topic
from app.agent.intent.scores import STANDALONE, WORK_KINDS, ClassifierScores

IN_SCOPE, META, OUT_OF_SCOPE = "in_scope", "meta", "out_of_scope"
UNKNOWN = "unknown"
AMBIGUOUS = "ambiguous"
#: why code overruled the model's subject: a new thing was named (chunk 403), or a bare
#: follow-up was carried to a subject older than the latest one (chunk 406)
TOPIC_SWITCH, OLDER_SUBJECT = "topic_switch", "older_subject"


@dataclass(frozen=True, slots=True)
class Thresholds:
    """The numbers the decision reads. They belong to one classifier model: a 0.8 from one
    model does not mean a 0.8 from another, so each model gets its own tuned set and version."""

    version: str = "untuned"
    out_of_scope: float = 0.80
    meta: float = 0.80
    #: the least a work kind must score to be believed; below it the work is "unknown"
    work: Mapping[str, float] = field(default_factory=lambda: dict.fromkeys(WORK_KINDS, 0.60))
    #: a capability is left out only below this; anything in doubt stays offered
    capability_exclude: float = 0.10
    #: two focus options closer than this cannot be told apart
    focus_margin: float = 0.15
    #: the least a subject must score to be carried
    focus_min: float = 0.50
    has_reference: float = 0.60
    unsupported: float = 0.80


@dataclass(frozen=True, slots=True)
class IntentResult:
    """What a message is. It names no agent, no model and no tool: the orchestrator plans those."""

    scope: str  # in_scope | meta | out_of_scope
    work: str  # lookup | analysis | diagnosis | action | unknown
    capabilities: frozenset[str]
    focus: str  # a shortlisted subject id | standalone | ambiguous
    #: the subjects to offer when the focus is ambiguous, likeliest first; empty = ask to rephrase
    clarify_options: tuple[str, ...] = ()
    is_unsupported_candidate: bool = False
    work_override: str | None = None
    thresholds_version: str = "untuned"
    #: "" when the subject is the model's; else the rule that changed it
    focus_rule: str = ""

    @property
    def needs_clarification(self) -> bool:
        return self.focus == AMBIGUOUS


def decide(
    scores: ClassifierScores, thresholds: Thresholds, *, work_override: str | None = None,
    question: str = "", subjects: Sequence[SubjectOption] = (),
) -> IntentResult:
    """The result for one scored message.

    (lookup 0.82, analytics 0.95, logs 0.06, subject s1 0.91) -> lookup, {analytics}, focus s1 ;
    (analysis 0.46, diagnosis 0.44) -> work "unknown" ;
    (two subjects at 0.48 and 0.44) -> focus "ambiguous", both offered ;
    (work_override "action") -> work "action" whatever the model scored ;
    (a carried subject, the question does not point back and names a thing the subject does not
    hold: `question` and `subjects` given) -> focus "standalone" ;
    ("and the day before?" carried to s1 while s2 is the latest subject) -> "ambiguous", s1 and s2
    """
    capabilities = frozenset(
        name for name, score in scores.capabilities.items()
        if score >= thresholds.capability_exclude
    )
    # Step 1: A request counts as unsupported only when the model is sure AND no capability
    # is wanted, so that low confidence alone can never refuse a real question; a command
    # the person is allowed to use already names its own tool, so it is never one.
    is_unsupported_candidate = (
        work_override is None
        and scores.unsupported >= thresholds.unsupported
        and not capabilities
    )
    focus, clarify_options = _focus(scores, thresholds)
    # Step 2: A question that does not point back and names something new in its own words is a
    # new topic, whatever the model scored for an earlier subject (chunk 403).
    summaries = {subject.id: subject.summary for subject in subjects}
    focus_rule = ""
    if (focus in summaries and scores.has_reference < thresholds.has_reference
            and is_new_topic(question, summaries[focus])):
        focus, clarify_options, focus_rule = STANDALONE, (), TOPIC_SWITCH
    # Step 3: A follow-up that only says when ("and the day before?") and was carried to a subject
    # older than the latest one is asked about, because the person more likely meant what they
    # asked last and the model's confidence alone was shown to be wrong on dev (chunk 406).
    elif _is_older_subject_carried(focus, scores, thresholds, question, subjects):
        focus, focus_rule = AMBIGUOUS, OLDER_SUBJECT
        clarify_options = tuple(sorted(summaries, key=lambda sid: -scores.focus.get(sid, 0.0)))
    return IntentResult(
        scope=_scope(scores, thresholds),
        work=work_override or _work(scores, thresholds),
        capabilities=capabilities,
        focus=focus,
        clarify_options=clarify_options,
        is_unsupported_candidate=is_unsupported_candidate,
        work_override=work_override,
        thresholds_version=thresholds.version,
        focus_rule=focus_rule,
    )


def _is_older_subject_carried(
    focus: str, scores: ClassifierScores, thresholds: Thresholds, question: str,
    subjects: Sequence[SubjectOption],
) -> bool:
    """Whether a bare follow-up that points back is being carried to a subject that is not the
    latest. Without a marked latest subject (an old caller) the rule stays out.

    ("and the day before?", focus s1, latest s2) -> True ; (focus s2, latest s2) -> False ;
    ("back to the short releases", focus s1, latest s2) -> False
    """
    latest = {subject.id for subject in subjects if subject.is_latest}
    carried = {subject.id for subject in subjects}
    return (focus in carried and bool(latest) and focus not in latest
            and scores.has_reference >= thresholds.has_reference
            and is_bare_follow_up(question))


def _scope(scores: ClassifierScores, thresholds: Thresholds) -> str:
    """Off topic or a greeting only when the model is sure; doubt lets the question through.

    (out_of_scope 0.97) -> "out_of_scope" ; (meta 0.9) -> "meta" ; (out_of_scope 0.6) -> "in_scope"
    """
    if scores.scope[OUT_OF_SCOPE] >= thresholds.out_of_scope:
        return OUT_OF_SCOPE
    if scores.scope[META] >= thresholds.meta:
        return META
    return IN_SCOPE


def _work(scores: ClassifierScores, thresholds: Thresholds) -> str:
    """The likeliest kind of work when it is believed, else "unknown".

    (lookup 0.82, threshold 0.60) -> "lookup" ; (analysis 0.46, diagnosis 0.44) -> "unknown"
    """
    kind = max(scores.work, key=scores.work.get)
    return kind if scores.work[kind] >= thresholds.work[kind] else UNKNOWN


def _focus(scores: ClassifierScores, thresholds: Thresholds) -> tuple[str, tuple[str, ...]]:
    """What the question refers to, and the subjects to offer when that is unclear.

    Five rules, first match wins:
    (no saved subject, points back) -> ("ambiguous", ()) ; (no saved subject) -> standalone ;
    (two options within the margin) -> ("ambiguous", the close subjects) ;
    (standalone leads, points back) -> ("ambiguous", every subject) ;
    (a weak leader, points back) -> ("ambiguous", every subject) ; (a clear leader) -> its id
    """
    points_back = scores.has_reference >= thresholds.has_reference
    # options from the likeliest down; ties keep the shortlist's own order
    ranked = sorted(scores.focus, key=lambda option: -scores.focus[option])
    subjects = tuple(option for option in ranked if option != STANDALONE)
    # Rule 1: nothing was saved, so there is nothing to choose between.
    if not subjects:
        return (AMBIGUOUS, ()) if points_back else (STANDALONE, ())
    top, runner_up = ranked[0], ranked[1]
    # Rule 2: the two likeliest options cannot be told apart.
    if scores.focus[top] - scores.focus[runner_up] < thresholds.focus_margin:
        close = tuple(
            subject for subject in subjects
            if scores.focus[top] - scores.focus[subject] < thresholds.focus_margin
        )
        return AMBIGUOUS, close
    # Rule 3: the question stands alone, unless its words point back at something.
    if top == STANDALONE:
        return (AMBIGUOUS, subjects) if points_back else (STANDALONE, ())
    # Rule 4: a subject leads but too weakly to be carried.
    if scores.focus[top] < thresholds.focus_min:
        return (AMBIGUOUS, subjects) if points_back else (STANDALONE, ())
    # Rule 5: a clear leader is carried.
    return top, ()
