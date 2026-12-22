"""The shortlist: the earlier subjects a new question may refer to, at most four.

Chosen in code, never by a model. A subject of a site the person can no longer see is dropped
first. What is left is ranked: a subject the question names, then one the person stated in
their own words, then the most recent.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from typing import Callable, Sequence

from app.agent.context.subjects import ENTITY_ARGS, LABELS, STRONG, TOOL_ARGS, FocusSubject, confirmed
from app.agent.intent.classifier import SubjectOption

MAX_SUBJECTS = 4
#: the frame arguments that still say what a subject is about, when no thing is named
RECOGNISABLE_FRAME = ("where", "metric", "measure", "group_by")
ALL_SITES = "all"


@dataclass(frozen=True, slots=True)
class Shortlist:
    """What the classifier is offered (`options`) and the subjects behind those ids."""

    options: tuple[SubjectOption, ...]
    subjects: tuple[FocusSubject, ...]

    def subject(self, subject_id: str) -> FocusSubject | None:
        return next((s for s in self.subjects if s.id == subject_id), None)

    def is_recognisable(self, subject_id: str) -> bool:
        """Whether a person could tell what choosing this subject means (chunk 404).

        (route BRI14 on a day) -> True ; (a filter such as shortfall<0) -> True ;
        (only a day) -> False: its label would be "An earlier question on 21 Dec"
        """
        subject = self.subject(subject_id)
        return subject is not None and any(
            key in subject.fields for key in (*ENTITY_ARGS, *RECOGNISABLE_FRAME))

    def label(self, subject_id: str, now: datetime) -> str:
        """What a person is shown for one offered subject (`label_of`); "" when not offered.

        ("s1" = route 14 on 17 Dec at BRI) -> "Route 14 on 17 Dec, BRI, 5 min ago"
        """
        subject = self.subject(subject_id)
        return "" if subject is None else label_of(subject, now)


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
    return Shortlist(
        options=tuple(SubjectOption(id=s.id, summary=summary_of(s, now)) for s in ranked),
        subjects=tuple(ranked),
    )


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


def label_of(subject: FocusSubject, now: datetime) -> str:
    """One line a person can choose on a card: the things named, the days, the site, how old.
    `summary_of` is the same subject as fields, for the classifier.

    (route=14, day=2026-12-17, at BRI, 12 minutes old) -> "Route 14 on 17 Dec, BRI, 12 min ago" ;
    (where=shortfall<0, group_by=item_number, day=2026-09-18) -> "Shortfall<0 by item number
    on 18 Sep, BRI, 12 min ago" ; (no field at all, every site) -> "An earlier question, all
    sites, 12 min ago"
    """
    fields = subject.fields
    # Step 1: Lead with the things the question was about, because a person recognises
    # "route 14" sooner than the way its figures were cut.
    things = [f"{(LABELS[key] or (key,))[0]} {fields[key]}" for key in ENTITY_ARGS if key in fields]
    if not things:
        measure = fields.get("where") or fields.get("metric") or fields.get("measure")
        cut = fields.get("group_by")
        things = [" by ".join(part.replace("_", " ") if part is cut else part
                              for part in (measure, cut) if part)]
    what = ", ".join(thing for thing in things if thing) or "an earlier question"
    # Step 2: Say when the figures were for, so that two subjects about the same thing on
    # different days can be told apart.
    when = _when(fields)
    site = subject.site_id if subject.site_id not in (None, ALL_SITES) else "all sites"
    line = ", ".join([f"{what}{when}", site, _age(subject.asked_at, now)])
    return line[0].upper() + line[1:]


def _when(fields: dict[str, str]) -> str:
    """The days a subject covered, as words to follow what it was about.

    ({"day": "2026-12-17"}) -> " on 17 Dec" ; ({"start": "2026-12-01", "end": "2026-12-07"}) ->
    " from 1 Dec to 7 Dec" ; ({"days": "10"}) -> " over 10 days" ; ({}) -> ""
    """
    day = fields.get("day") or fields.get("date")
    if day:
        return f" on {_day(day)}"
    if fields.get("start") and fields.get("end"):
        return f" from {_day(fields['start'])} to {_day(fields['end'])}"
    if fields.get("days"):
        return f" over {fields['days']} days"
    return ""


def _day(value: str) -> str:
    """A stored day as a person writes it; anything that is not a date stays as it is.

    >>> _day("2026-12-17")
    '17 Dec'
    >>> _day("yesterday")
    'yesterday'
    """
    try:
        parsed = date.fromisoformat(value[:10])
    except ValueError:
        return value
    return f"{parsed.day} {parsed.strftime('%b')}"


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
