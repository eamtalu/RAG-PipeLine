"""Whether a question names a published business word (plan C10, review of step M).

The classifier may vote a question unsupported; a request is called unsupported only after the
dictionary has no published metric for it. The channel puts the published words on the request
(`AgentRequest.glossary`); this says whether the question names one of them, as whole words, the
way the dictionary matches them (lower case, hyphens and underscores as spaces).
"""

from __future__ import annotations

import re
from typing import Mapping, Sequence


_NOT_A_WORD = re.compile(r"[^A-Za-z0-9_\- ]")


def _plain(words: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[-_]", " ", words)).strip().lower()


def names_a_published_word(question: str, glossary: Mapping[str, Sequence[str]]) -> bool:
    """Whether the question names any glossary word as whole words.

    >>> names_a_published_word("What was the FILL-RATE at Brighton?", {"metrics": ("Fill rate",)})
    True
    >>> names_a_published_word("refill rates of the printers", {"metrics": ("fill rate",)})
    False
    """
    text = " " + _plain(_NOT_A_WORD.sub(" ", question)) + " "
    return any(f" {_plain(word)} " in text
               for words in glossary.values() for word in words if _plain(word))
