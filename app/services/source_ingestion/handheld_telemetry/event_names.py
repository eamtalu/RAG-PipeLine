"""One stable `area.action` name for every event a handheld sends.

Most events already arrive as `area.action` (`net.call`, `session.login`). Some arrive as a
sentence whose last words vary ("Picking Configuration for Split Pick"), which would make one
event look like many when counted. Used by `parser.py`; the raw name is always kept beside it.
"""

from __future__ import annotations

import re

#: The longest name `handheld_events.event` holds.
MAX_EVENT_NAME = 64

_AREA_ACTION = re.compile(r"^[a-z0-9_]+(\.[a-z0-9_]+)+$")
_NOT_A_WORD_CHARACTER = re.compile(r"[^a-z0-9]+")

#: Sentences the app sends, by how they start (lower case), and the name they are filed under.
#: The part after the prefix is the work type, which the line already carries in `transaction`.
_SENTENCE_PREFIXES: tuple[tuple[str, str], ...] = (
    ("picking configuration", "picking.configuration"),
)


def normalise_event_name(raw_name: str) -> str:
    """The `area.action` name an event is stored and counted under.

    >>> normalise_event_name("net.call")
    'net.call'
    >>> normalise_event_name("Picking Configuration for Bulk Pick (Main)")
    'picking.configuration'
    >>> normalise_event_name("Battery Low Warning!")
    'other.battery_low_warning'
    >>> normalise_event_name("")
    'other.unnamed'
    """
    name = raw_name.strip()
    if _AREA_ACTION.match(name):
        return name[:MAX_EVENT_NAME]
    lowered = name.lower()
    for prefix, filed_under in _SENTENCE_PREFIXES:
        if lowered.startswith(prefix):
            return filed_under
    slug = _NOT_A_WORD_CHARACTER.sub("_", lowered).strip("_") or "unnamed"
    return f"other.{slug}"[:MAX_EVENT_NAME].rstrip("_")
