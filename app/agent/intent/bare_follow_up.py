"""Whether a message only shifts the time of an earlier question, naming nothing (chunk 406).

"and the day before?" says when, never what. On dev, 22 December 2026, the classifier carried
such a message to an older subject with confidence although a newer one had just been asked
about. The decision (`decision.decide`) uses this test to ask the person instead, unless the
subject chosen is the latest one. A message that names a kind of thing ("that route", "the short
releases") or asks something of its own ("is it still happening?") is not bare: its words say
which subject is meant.
"""

from __future__ import annotations

import re

#: words that join a follow-up to what came before without saying what it is about
_JOINING = frozenset({
    "and", "what", "about", "how", "the", "a", "an", "for", "of", "same", "again", "then",
    "please", "also", "too", "as", "well", "on", "in", "from", "to", "that", "one", "ones",
})
#: words that say when
_TIME = frozenset({
    "yesterday", "today", "tomorrow", "tonight", "day", "days", "week", "weeks", "month",
    "months", "year", "before", "after", "last", "previous", "prior", "next", "this", "morning",
    "afternoon", "evening", "night", "earlier", "later", "ago", "weekend", "monday", "tuesday",
    "wednesday", "thursday", "friday", "saturday", "sunday", "jan", "feb", "mar", "apr", "may",
    "jun", "jul", "aug", "sep", "oct", "nov", "dec", "january", "february", "march", "april",
    "june", "july", "august", "september", "october", "november", "december",
})
_DAY_NUMBER = re.compile(r"\d{1,4}(st|nd|rd|th)?")


def is_bare_follow_up(question: str) -> bool:
    """Whether every word of the message only joins or says when, and at least one says when.

    >>> is_bare_follow_up("and the day before?"), is_bare_follow_up("what about yesterday?")
    (True, True)
    >>> is_bare_follow_up("and route 31?"), is_bare_follow_up("is it still happening?")
    (False, False)
    """
    words = re.findall(r"[a-z0-9]+", question.lower())
    is_time = [word in _TIME or bool(_DAY_NUMBER.fullmatch(word)) for word in words]
    return any(is_time) and all(
        when or word in _JOINING for word, when in zip(words, is_time))
