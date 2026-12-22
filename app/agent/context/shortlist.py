"""The shortlist: the earlier subjects a new question may refer to, at most four.

Chosen in code, never by a model. A subject of a site the person can no longer see is dropped
first. What is left is ranked: a subject the question names, then one the person stated in
their own words, then the most recent.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Callable, Sequence

from app.agent.context.subject_labels import card_labels, label_of
from app.agent.context.subjects import STRONG, TOOL_ARGS, FocusSubject, confirmed
from app.agent.intent.classifier import SubjectOption

MAX_SUBJECTS = 4
ALL_SITES = "all"


@dataclass(frozen=True, slots=True)
class Shortlist:
    """What the classifier is offered (`options`) and the subjects behind those ids."""

    options: tuple[SubjectOption, ...]
    subjects: tuple[FocusSubject, ...]

    def subject(self, subject_id: str) -> FocusSubject | None:
        return next((s for s in self.subjects if s.id == subject_id), None)

    def is_recognisable(self, subject_id: str) -> bool:
        """Whether a person could tell what choosing this subject means (chunks 404, 406).

        (route BRI14 on a day) -> True ; (short releases) -> True ; (only a day, or a filter
        no words describe) -> False
        """
        subject = self.subject(subject_id)
        return subject is not None and bool(label_of(subject))

    def labels(self, subject_ids: Sequence[str], now: datetime) -> dict[str, str]:
        """The card's labels for these subjects, in this order, recognisable ones only.

        (["s1", "s2"], route 14 and short items) -> {"s1": "Route 14 - 17 Dec", "s2": "Short items"}
        """
        chosen = [s for s in (self.subject(sid) for sid in subject_ids) if s is not None]
        return card_labels(chosen, now)


def shortlist(
    subjects: Sequence[FocusSubject],
    *,
    question: str,
    now: datetime,
    can_see: Callable[[str | None], bool] = lambda site: True,
    limit: int = MAX_SUBJECTS,
) -> Shortlist:
    """The subjects to offer for this question, likeliest first.

    (7 subjects, "and yesterday?") -> the 4 most recent ;
    (a subject with route=14 from half an hour ago, "back to route 14") -> that one first ;
    (a subject of a site the person lost) -> never offered. A store that already rechecked
    today's access when it read the rows needs no `can_see`.
    """
    # Step 1: Check today's access before anything is ranked, because a subject of a site
    # the person lost must not reach a model even as one line of a list.
    visible = [subject for subject in subjects if can_see(subject.site_id)]
    ranked = sorted(
        visible,
        key=lambda s: (not _is_named(s, question), s.provenance not in STRONG, -s.asked_at.timestamp()),
    )[:limit]
    # Step 2: Mark the subject of the most recent turn, so that the decision can ask before a
    # bare follow-up is carried to an older one (chunk 406). It is never shown to the model.
    newest = max((s.asked_at for s in ranked), default=None)
    options = tuple(
        SubjectOption(id=s.id, summary=summary_of(s, now), is_latest=s.asked_at == newest)
        for s in ranked)
    return Shortlist(options=options, subjects=tuple(ranked))


def _is_named(subject: FocusSubject, question: str) -> bool:
    """Whether the question itself names one of the subject's things, by the same strict
    rule that decides a field's source: "the last 14 days" does not name route 14."""
    return any(confirmed(question, key, value) for key, value in subject.fields.items())


def summary_of(subject: FocusSubject, now: datetime) -> str:
    """One line a classifier can choose: the site, what the person named, what a tool chose,
    and how old it is.

    (route=14 typed, day chosen by a tool, at BRI, 12 minutes old) -> "site=BRI | the person
    named: route=14 | chosen by a tool: day=2026-12-17 | 12 min ago"
    """
    parts = [f"site={subject.site_id or ALL_SITES}"]
    for title, fields in (("the person named", subject.fields_from(*STRONG)),
                          ("chosen by a tool", subject.fields_from(TOOL_ARGS))):
        if fields:
            parts.append(f"{title}: " + " ".join(f"{k}={v}" for k, v in fields.items()))
    return " | ".join([*parts, _age(subject.asked_at, now)])


def _age(then: datetime, now: datetime) -> str:
    """How long ago, in the largest unit that fits.

    (12 minutes) -> "12 min ago" ; (3 hours) -> "3 h ago" ; (4 days) -> "4 days ago"
    """
    minutes = max(0, int((now - then).total_seconds() // 60))
    if minutes < 60:
        return f"{minutes} min ago"
    if minutes < 48 * 60:
        return f"{minutes // 60} h ago"
    return f"{minutes // (24 * 60)} days ago"
