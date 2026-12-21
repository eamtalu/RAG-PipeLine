"""The classifier's scores, checked: what the small model said about one message.

The model fills in a fixed form and nothing else. `parse_scores` is the only way to get a
`ClassifierScores`, so every score the decision reads has already been checked: the expected
keys, numbers from 0 to 1, choices that say something, and focus options that were really offered.
Anything else is a `ClassifierFailure` with a named reason; nothing is repaired by guessing.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Mapping, Sequence

SCOPES = ("in_scope", "meta", "out_of_scope")
WORK_KINDS = ("lookup", "analysis", "diagnosis", "action")
CAPABILITIES = ("analytics", "logs", "tasks")
STANDALONE = "standalone"
SIGNALS = ("has_reference", "unsupported")
#: the form's five groups; every group is an object of numbers, never a bare number, because
#: a model (Claude Haiku 5.5, 21 Dec 2026) wrote bare numbers after objects as broken text
FIELDS = frozenset({"scope", "work", "capabilities", "focus", "signals"})

#: why a reply was refused
SCHEMA, BAD_SCORE, UNKNOWN_FOCUS = "schema", "bad_score", "unknown_focus"


class ClassifierFailure(Exception):
    """The classifier's reply cannot be used; `reason` says why, for the trace."""

    def __init__(self, reason: str, detail: str = ""):
        super().__init__(f"{reason}: {detail}" if detail else reason)
        self.reason = reason


@dataclass(frozen=True, slots=True)
class ClassifierScores:
    """One message scored. Scope, work and focus are one choice each: they add up to 1 at
    most, and what is missing is the model's doubt. Capabilities, has_reference and unsupported
    are independent yes-or-no scores."""

    scope: Mapping[str, float]
    work: Mapping[str, float]
    capabilities: Mapping[str, float]
    focus: Mapping[str, float]
    has_reference: float
    unsupported: float


def parse_scores(raw: Any, shortlist: Sequence[str]) -> ClassifierScores:
    """The checked scores of a classifier reply, or a `ClassifierFailure` naming what is wrong.

    (a reply with every field, focus over the shortlisted ids) -> ClassifierScores ;
    (a field missing or extra) -> failure "schema" ; (a score of 1.4) -> failure "bad_score" ;
    (a focus id that was never offered) -> failure "unknown_focus"
    """
    if not isinstance(raw, Mapping) or set(raw) != FIELDS:
        raise ClassifierFailure(SCHEMA, f"the reply must have exactly the fields {sorted(FIELDS)}")
    # Step 1: Refuse an invented focus id before anything else, because carrying context for
    # a subject nobody offered would attach the question to the wrong conversation topic.
    focus_options = (*shortlist, STANDALONE)
    _refuse_unknown_focus(raw["focus"], focus_options)
    signals = _independent("signals", raw["signals"], SIGNALS)
    return ClassifierScores(
        scope=_choice("scope", raw["scope"], SCOPES, may_be_empty=False),
        # a greeting asks for no work at all, so every kind at zero is an honest reply
        work=_choice("work", raw["work"], WORK_KINDS, may_be_empty=True),
        capabilities=_independent("capabilities", raw["capabilities"], CAPABILITIES),
        # with no subject on offer there is nothing to choose, and some models then score
        # the one option at 0; with subjects on offer a reply of all zeros says nothing
        focus=_choice("focus", raw["focus"], focus_options, may_be_empty=not shortlist),
        has_reference=signals["has_reference"],
        unsupported=signals["unsupported"],
    )


def _refuse_unknown_focus(raw: Any, options: Sequence[str]) -> None:
    """Raise when the focus names an id that was not offered.

    ({"s9": 0.3}, ("s1", "standalone")) -> failure "unknown_focus" ; ({"s1": 1}, ...) -> None
    """
    if isinstance(raw, Mapping):
        unknown = sorted(str(key) for key in raw if key not in options)
        if unknown:
            raise ClassifierFailure(UNKNOWN_FOCUS, f"{unknown[0]!r} was not on the shortlist")


def _score(name: str, value: Any) -> float:
    """A number from 0 to 1, or a failure; True and False are not numbers here.

    >>> _score("unsupported", 0.25)
    0.25
    """
    is_number = isinstance(value, (int, float)) and not isinstance(value, bool)
    if not is_number or not math.isfinite(value) or not 0.0 <= value <= 1.0:
        raise ClassifierFailure(BAD_SCORE, f"{name} must be a number from 0 to 1")
    return float(value)


def _independent(name: str, raw: Any, keys: Sequence[str]) -> dict[str, float]:
    """One score per key, each on its own; they are never made to add up.

    >>> _independent("capabilities", {"analytics": 0.7, "logs": 0.6, "tasks": 0}, CAPABILITIES)
    {'analytics': 0.7, 'logs': 0.6, 'tasks': 0.0}
    """
    if not isinstance(raw, Mapping) or set(raw) != set(keys):
        raise ClassifierFailure(SCHEMA, f"{name} must have exactly the options {list(keys)}")
    return {key: _score(f"{name}.{key}", raw[key]) for key in keys}


def _choice(
    name: str, raw: Any, keys: Sequence[str], *, may_be_empty: bool
) -> dict[str, float]:
    """One choice among the keys. Scores that add up to less than 1 are kept as given: the
    rest is doubt, and doubt must never be scaled up into confidence. More than 1 is scaled down.

    >>> _choice("work", {"lookup": 0.3, "analysis": 0.2, "diagnosis": 0, "action": 0},
    ...         WORK_KINDS, may_be_empty=True)
    {'lookup': 0.3, 'analysis': 0.2, 'diagnosis': 0.0, 'action': 0.0}
    >>> _choice("scope", {"in_scope": 1, "meta": 1, "out_of_scope": 0}, SCOPES, may_be_empty=False)
    {'in_scope': 0.5, 'meta': 0.5, 'out_of_scope': 0.0}
    """
    scores = _independent(name, raw, keys)
    total = sum(scores.values())
    if total == 0 and not may_be_empty:
        raise ClassifierFailure(BAD_SCORE, f"{name} scores every option at 0")
    if total <= 1.0:
        return scores
    return {key: value / total for key, value in scores.items()}
