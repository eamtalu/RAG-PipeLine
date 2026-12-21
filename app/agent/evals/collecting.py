"""Collects one model's scores for the labelled cases, under a spend limit.

`score_cases` asks the classifier one case at a time and keeps each reply or the reason it
failed. `SpendMeter` hears every provider call (it is the guarded model's `on_call`) and stops
the collection once the limit is reached, so a benchmark cannot cost more than was agreed.
Replies are written to a file and read back, so thresholds can be tuned again and again
without paying for the same answers twice.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Mapping, Protocol, Sequence

from app.agent.contracts import ModelPrice
from app.agent.evals.cases import EvalCase
from app.agent.gateway.accounting import cost_of
from app.agent.intent.classifier import SubjectOption
from app.agent.intent.scores import ClassifierFailure, ClassifierScores, parse_scores
from app.agent.runtime.trace import cache_tokens_of


class CaseClassifier(Protocol):
    """What `score_cases` needs of a classifier; `QuestionClassifier` is one."""

    async def score(
        self,
        question: str,
        *,
        subjects: Sequence[SubjectOption],
        glossary: Mapping[str, Sequence[str]],
        timeout_seconds: float,
    ) -> ClassifierScores:
        """(a question, its subjects) -> ClassifierScores ; (an unusable reply) -> ClassifierFailure"""


@dataclass(slots=True)
class SpendMeter:
    """Adds up what the provider calls of one benchmark cost, against a limit in USD."""

    price: ModelPrice
    limit_usd: float
    calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cached_tokens: int = 0
    cache_write_tokens: int = 0
    latencies_ms: list[int] = field(default_factory=list)

    def record(self, *, ms: int, ok: bool, usage: Mapping[str, Any] | None, **_: Any) -> None:
        """One provider call as the guard reports it; a failed call still counts as a call.

        (ms=100, usage={"input_tokens": 900, "output_tokens": 80}) -> calls 1, tokens added
        """
        usage = usage or {}
        self.calls += 1
        self.input_tokens += int(usage.get("input_tokens") or 0)
        self.output_tokens += int(usage.get("output_tokens") or 0)
        cache_read, cache_write = cache_tokens_of(usage)
        self.cached_tokens += cache_read
        self.cache_write_tokens += cache_write
        self.latencies_ms.append(int(ms))

    @property
    def spent_usd(self) -> float:
        return cost_of(
            self.price, input_tokens=self.input_tokens, output_tokens=self.output_tokens,
            cached_tokens=self.cached_tokens, cache_write_tokens=self.cache_write_tokens,
        ) or 0.0

    @property
    def is_spent(self) -> bool:
        return self.spent_usd >= self.limit_usd


@dataclass(frozen=True, slots=True)
class Reply:
    """What the model gave for one case: its checked scores, or why there are none."""

    case_id: str
    scores: ClassifierScores | None
    failure: str | None
    detail: str = ""  # what exactly was wrong with a failed reply, for the person reading the run


async def score_cases(
    classifier: CaseClassifier,
    cases: Sequence[EvalCase],
    *,
    glossary: Mapping[str, Sequence[str]],
    timeout_seconds: float,
    meter: SpendMeter,
) -> list[Reply]:
    """One reply per case, in order, until the cases or the money run out.

    (3 cases, a limit that 2 calls reach) -> 2 replies ; (a reply that is not the form) ->
    Reply(scores=None, failure="schema")
    """
    replies: list[Reply] = []
    for case in cases:
        # Step 1: Look at the meter before each call, not after the run, because the limit is
        # a promise about money already agreed with the owner.
        if meter.is_spent:
            break
        try:
            scores = await classifier.score(
                case.question, subjects=case.subjects, glossary=glossary,
                timeout_seconds=timeout_seconds,
            )
        except ClassifierFailure as failure:
            replies.append(Reply(case.id, None, failure.reason, str(failure)))
        else:
            replies.append(Reply(case.id, scores, None))
    return replies


def scored_pairs(
    cases: Sequence[EvalCase], replies: Sequence[Reply]
) -> list[tuple[EvalCase, ClassifierScores | None]]:
    """Each reply beside its case, for grading; a case nobody asked about is left out.

    ([a, b, c], replies for a and b) -> [(a, scores), (b, None when it failed)]
    """
    by_id = {reply.case_id: reply for reply in replies}
    return [(case, by_id[case.id].scores) for case in cases if case.id in by_id]


def replies_to_json(replies: Sequence[Reply]) -> str:
    """The replies as text for a file.

    ([Reply("a", scores, None)]) -> '[{"case_id": "a", "failure": null, "scores": {...}}]'
    """
    return json.dumps(
        [
            {"case_id": reply.case_id, "failure": reply.failure, "detail": reply.detail,
             "scores": _as_form(reply.scores)}
            for reply in replies
        ],
        indent=1, sort_keys=True,
    )


def replies_from_json(text: str, cases: Sequence[EvalCase]) -> list[Reply]:
    """The replies of a file, each checked again against its case's subjects.

    (the text of `replies_to_json`, the same cases) -> the same replies
    """
    shortlists = {case.id: tuple(subject.id for subject in case.subjects) for case in cases}
    return [
        Reply(
            entry["case_id"],
            None if entry["scores"] is None
            else parse_scores(entry["scores"], shortlists[entry["case_id"]]),
            entry["failure"],
            entry.get("detail", ""),
        )
        for entry in json.loads(text)
    ]


def _as_form(scores: ClassifierScores | None) -> dict[str, Any] | None:
    """Scores in the shape the model filled in, so `parse_scores` can read them back."""
    if scores is None:
        return None
    return {
        "scope": dict(scores.scope), "work": dict(scores.work),
        "capabilities": dict(scores.capabilities), "focus": dict(scores.focus),
        "signals": {"has_reference": scores.has_reference, "unsupported": scores.unsupported},
    }
