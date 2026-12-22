"""Whether a question names a new thing, so that an earlier subject must not be carried (chunk 403).

The classifier scores which earlier subject a question refers to, and separately whether the
question points back at all (`has_reference`). On dev, 22 December 2026, it gave a standalone
"was route 14 late yesterday?" a low `has_reference` and still scored the earlier stock subject
high. This module lets code settle that case from the person's own words: a question that names
a thing by its label and a value ("route 14", "request 5581590") which the subject does not hold
is about something new. The decision (`decision._focus`) uses it only when the question does not
point back, so a real follow-up ("and route 15?") keeps its subject.
"""

from __future__ import annotations

import re

from app.agent.context.subjects import LABELS

# a value that can only be an identifier: it holds a digit ("14", "BRI14", "0089123", "H-07")
_VALUE = r"([A-Za-z]*\d[\w-]*)"
_FIELD = re.compile(r"(\w+)=([^\s|]+)")


def named_things(text: str) -> dict[str, str]:
    """The things a text names by label and value, field name to value.

    >>> named_things("was route 14 late yesterday?")
    {'route': '14'}
    >>> named_things("show me the last 14 days")
    {}
    """
    found: dict[str, str] = {}
    for field, labels in LABELS.items():
        if not labels or field in found:
            continue
        alternatives = "|".join(re.escape(label) for label in labels)
        match = re.search(
            rf"(?<!\w)(?:{alternatives})s?\s*(?:number|no\.?|#|id)?\s*{_VALUE}(?![\w.])",
            text, re.IGNORECASE)
        if match:
            found[field] = match.group(1)
    return found


def summary_fields(summary: str) -> dict[str, str]:
    """The fields of a subject line in the form the classifier is offered; {} for a sentence.

    >>> summary_fields("site=BRI | the person named: route=BRI14 | 2 min ago")
    {'site': 'BRI', 'route': 'BRI14'}
    """
    return {key: value for key, value in _FIELD.findall(summary)}


def is_new_topic(question: str, summary: str) -> bool:
    """Whether the question names a thing the subject does not hold.

    >>> is_new_topic("was route 14 late?", "site=BRI | chosen by a tool: day=yesterday | 1 min ago")
    True
    >>> is_new_topic("was route 14 late?", "site=BRI | the person named: route=BRI14 | 1 min ago")
    False
    >>> is_new_topic("which items were short?", "site=BRI | chosen by a tool: day=yesterday | 1 min ago")
    False
    """
    named = named_things(question)
    if not named:
        return False
    # a subject offered as fields says what it holds; one offered as a sentence is read for the
    # same label-and-value pairs
    held = summary_fields(summary) or named_things(summary)
    return any(not _is_same(held.get(field), value) for field, value in named.items())


def _is_same(held: str | None, typed: str) -> bool:
    """Whether a typed value names the value a subject holds: equal, or its number after a code.

    >>> _is_same("BRI14", "14"), _is_same("14", "14"), _is_same("BRI14", "4"), _is_same(None, "14")
    (True, True, False, False)
    """
    if held is None:
        return False
    held, typed = held.lower(), typed.lower()
    if held == typed:
        return True
    prefix = held[: len(held) - len(typed)]
    return held.endswith(typed) and prefix.isalpha()
