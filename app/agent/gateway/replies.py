"""The fixed replies of a routed question: the words used when no answer model is called.

They are code, not model output, so the same situation always gets the same words. The text
for an off-topic question is the profile's own decline text and is not here.
"""

from __future__ import annotations

from typing import Sequence

GREETING = (
    "Hello. I can answer questions about this warehouse's picking, stock, deliveries and "
    "handheld logs, and I can set reminders and watches for you. Ask \"what can you do?\" "
    "for the full list."
)
CANNOT_YET = (
    "I can't do that yet. I can read this warehouse's data and keep your own reminders, "
    "schedules and watches. I cannot change stock, orders or settings, contact anyone, print, "
    "or control a device. Ask \"what can you do?\" to see what I can help with."
)
NO_PERMISSION = (
    "You do not have permission to do that. Ask your admin if that is wrong."
)
WHICH_ONE = "Which of these do you mean?"
#: the last choice of every card: the question is about something new (chunk 404)
NEW_QUESTION = "A new question"
REPHRASE = (
    "I am not sure what that refers to. Please say what you want to know in full, for "
    "example \"short releases at Brighton yesterday\"."
)


CHOICE_GONE = (
    "That choice is no longer available. Please ask your question again."
)


def which_one(lines: Sequence[str]) -> str:
    """The question for an unclear subject, with the subjects to choose from, one per line.

    >>> which_one(["Route 14 on 17 Dec, BRI, 5 min ago"])
    'Which of these do you mean?\\n- Route 14 on 17 Dec, BRI, 5 min ago'
    """
    return "\n".join([WHICH_ONE, *(f"- {line}" for line in lines)])
