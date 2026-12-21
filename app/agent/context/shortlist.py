"""The shortlist: the earlier subjects a new question may refer to, at most four.

Chosen in code, never by a model. A subject of a site the person can no longer see is dropped
first. What is left is ranked: a subject the question names, then one the person stated in
their own words, then the most recent.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Callable, Sequence

from app.agent.context.subjects import (
    ENTITY_ARGS,
    STRONG,
    FocusSubject,
    fields_line,
    is_named_in,
)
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


def shortlist(
    subjects: Sequence[FocusSubject],
    *,
    question: str,
    can_see: Callable[[str | None], bool],
    now: datetime,
    limit: int = MAX_SUBJECTS,
) -> Shortlist:
    """The subjects to offer for this question, likeliest first.

    (7 subjects, "and yesterday?") -> the 4 most recent ;
    (a subject with route=14 from half an hour ago, "back to route 14") -> that one first ;
    (a subject of a site the person lost) -> never offered
    """
    # Step 1: Check today's access before anything is ranked, because a subject of a site
    # the person lost must not reach a model even as one line of a list.
    visible = [subject for subject in subjects if can_see(subject.site_id)]
    ranked = sorted(
        visible,
        key=lambda s: (not _is_named(s, question), s.provenance not in STRONG, -s.asked_at.timestamp()),
    )[:limit]
    return Shortlist(
        options=tuple(SubjectOption(id=s.id, summary=_summary(s, now)) for s in ranked),
        subjects=tuple(ranked),
    )


def _is_named(subject: FocusSubject, question: str) -> bool:
    """Whether the question itself names one of the subject's things."""
    return any(
        is_named_in(question, subject.fields[key]) for key in ENTITY_ARGS if key in subject.fields
    )


def _summary(subject: FocusSubject, now: datetime) -> str:
    """One line a classifier can choose: the site, the fields, how they are known, how old.

    (route=14 day=2026-12-17 at BRI, typed, 12 minutes old) ->
    "site=BRI route=14 day=2026-12-17 (user_words, 12 min ago)"
    """
    site = subject.site_id or ALL_SITES
    return f"site={site} {fields_line(subject)} ({subject.provenance}, {_age(subject.asked_at, now)})"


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
