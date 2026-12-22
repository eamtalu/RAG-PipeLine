"""What a person reads for an earlier subject on the clarification card (chunks 395, 404, 406).

The classifier is offered each subject as a line of fields (`shortlist.summary_of`). A person
needs words: "Short items, partly picked - yesterday", "Route 14 - 17 Dec". The words come from
the subject's own fields: a named thing first, else the measure its filters describe, else the
kind of data its tools read. A filter is never shown as written ("shortfall<0"), and a subject
none of these can describe gets no label, so the card does not offer it.
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Mapping, Sequence

from app.agent.context.subjects import ENTITY_ARGS, LABELS, FocusSubject

ALL_SITES = "all"
#: the kind of data a tool reads, for a subject that names no thing and no measure
TOOL_WORDS: Mapping[str, str] = {
    "aggregate_releases": "Releases",
    "at_risk_vans": "Vans at risk",
    "at_risk_history": "Vans at risk",
    "search_transactions": "Handheld calls",
    "count_transactions": "Handheld calls",
    "find_errors": "Errors",
    "search_entries": "Log entries",
}


def label_of(subject: FocusSubject) -> str:
    """The subject as words: what it was about, then when; "" when nothing can say what.

    (route=14, day=2026-12-17) -> "Route 14 - 17 Dec" ; (where=shortfall<0, picked>0,
    group_by=item_number, day=yesterday) -> "Short items, partly picked - yesterday" ;
    (where=status=3 only) -> ""
    """
    what = _what(subject.fields)
    if not what:
        return ""
    when = _when(subject.fields)
    return f"{what} - {when}" if when else what


def card_labels(subjects: Sequence[FocusSubject], now: datetime) -> dict[str, str]:
    """The labels of the subjects on one card, told apart where their words alone are the same.

    (route 14 at BRI, route 14 at LON) -> {"s1": "Route 14 at BRI", "s2": "Route 14 at LON"} ;
    (route 14 asked 30 and 2 min ago) -> {"s1": "Route 14, 30 min ago", "s2": "Route 14, 2 min ago"}
    """
    # Step 1: Name the site only when the card's subjects span more than one, because the
    # person already sees their selected site and repeating it on every button is noise.
    sites = {subject.site_id or ALL_SITES for subject in subjects}
    labels: dict[str, str] = {}
    for subject in subjects:
        what = _what(subject.fields)
        if not what:
            continue
        if len(sites) > 1:
            site = subject.site_id if subject.site_id not in (None, ALL_SITES) else "all sites"
            what = f"{what} at {site}"
        when = _when(subject.fields)
        labels[subject.id] = f"{what} - {when}" if when else what
    # Step 2: Add the age to labels that are still the same, otherwise two buttons would read
    # alike and the person could not tell which one they mean.
    counts: dict[str, int] = {}
    for label in labels.values():
        counts[label] = counts.get(label, 0) + 1
    by_id = {subject.id: subject for subject in subjects}
    return {sid: (f"{label}, {_age(by_id[sid].asked_at, now)}" if counts[label] > 1 else label)
            for sid, label in labels.items()}


def _what(fields: Mapping[str, str]) -> str:
    """What the subject was about, in words; "" when no field says it in a way a person knows.

    ({"route": "14", "item_number": "100230"}) -> "Route 14, item 100230" ;
    ({"metric": "pick_rate", "group_by": "user"}) -> "Pick rate by user" ;
    ({"tools": "at_risk_vans"}) -> "Vans at risk"
    """
    things = [f"{(LABELS[key] or (key,))[0]} {fields[key]}" for key in ENTITY_ARGS if key in fields]
    words = (", ".join(things)
             or _release_words(fields.get("where", ""), fields.get("group_by", ""))
             or _metric_words(fields.get("metric") or fields.get("measure"),
                              fields.get("group_by", ""))
             or _tool_words(fields.get("tools", "")))
    return words[:1].upper() + words[1:]


def _release_words(where: str, group_by: str) -> str:
    """Release filters as the measure they select; "" when they are not about short releases.

    >>> _release_words("shortfall<0, picked>0", "item_number")
    'short items, partly picked'
    >>> _release_words("picked==0, shortfall<0", ""), _release_words("status=3", "")
    ('short releases, nothing picked', '')
    """
    terms = {term.strip().replace(" ", "") for term in where.split(",") if term.strip()}
    if not any(term in ("shortfall<0", "is_short", "is_short==1", "is_short=1") for term in terms):
        return ""
    base = "short items" if "item_number" in group_by else "short releases"
    is_nothing, is_partly = "picked==0" in terms, "picked>0" in terms
    if is_nothing and not is_partly:
        return f"{base}, nothing picked"
    if is_partly and not is_nothing:
        return f"{base}, partly picked"
    return base


def _metric_words(metric: str | None, group_by: str) -> str:
    """A named metric and its plain grouping; "" without a metric.

    >>> _metric_words("pick_rate", "user"), _metric_words("fill_rate", "item_number, lookup:x.y")
    ('pick rate by user', 'fill rate by item')
    """
    if not metric:
        return ""
    groups = [part.strip().replace("_number", "").replace("_", " ")
              for part in group_by.split(",") if part.strip() and ":" not in part]
    words = metric.replace("_", " ")
    return f"{words} by {', '.join(groups)}" if groups else words


def _tool_words(tools: str) -> str:
    """The kind of data the first known tool reads; "" when none is known.

    >>> _tool_words("count_transactions, find_errors"), _tool_words("describe_releases")
    ('Handheld calls', '')
    """
    names = (name.strip() for name in tools.split(","))
    return next((TOOL_WORDS[name] for name in names if name in TOOL_WORDS), "")


def _when(fields: Mapping[str, str]) -> str:
    """The days a subject covered, as a person writes them; "" when no field says.

    ({"day": "2026-12-17"}) -> "17 Dec" ; ({"day": "yesterday"}) -> "yesterday" ;
    ({"start": "2026-12-01", "end": "2026-12-07"}) -> "1 Dec to 7 Dec" ;
    ({"days": "7"}) -> "last 7 days"
    """
    day = fields.get("day") or fields.get("date")
    if day:
        return _day(day)
    if fields.get("start") and fields.get("end"):
        return f"{_day(fields['start'])} to {_day(fields['end'])}"
    if fields.get("days"):
        return f"last {fields['days']} days"
    return ""


def _day(value: str) -> str:
    """A stored day as a person writes it; anything that is not a date stays as it is.

    >>> _day("2026-12-17"), _day("yesterday")
    ('17 Dec', 'yesterday')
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
