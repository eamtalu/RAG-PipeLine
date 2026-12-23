"""Whether a question names a published business word (plan C10, review of step M).

The classifier may vote a question unsupported; a request is called unsupported only after the
dictionary has no published metric for it. The channel puts the published words on the request
(`AgentRequest.glossary`); this says whether the question names one of them, as whole words, the
way the dictionary matches them (lower case, hyphens and underscores as spaces).
"""

from __future__ import annotations

import re
import unicodedata
from typing import Mapping, Sequence


def _plain(words: str) -> str:
    """Words as both sides are matched: accents removed (composed or decomposed), case folded,
    every run of punctuation, hyphens and underscores one space (sixth review of step M: the
    same rule on the question, the glossary entry and `metrics.normalise`).

    >>> _plain("Taux de Conformité"), _plain("fill-rate"), _plain("kpi_042")
    ('taux de conformite', 'fill rate', 'kpi 042')
    >>> _plain("Fill rate (units)?")
    'fill rate units'
    """
    without_accents = "".join(c for c in unicodedata.normalize("NFKD", words)
                              if not unicodedata.combining(c))
    return " ".join(re.sub(r"[\W_]+", " ", without_accents).split()).casefold()


def names_a_published_word(question: str, glossary: Mapping[str, Sequence[str]]) -> bool:
    """Whether the question names any glossary word as whole words.

    >>> names_a_published_word("What was the FILL-RATE at Brighton?", {"metrics": ("Fill rate",)})
    True
    >>> names_a_published_word("refill rates of the printers", {"metrics": ("fill rate",)})
    False
    """
    text = " " + _plain(question) + " "
    return any(f" {_plain(word)} " in text
               for words in glossary.values() for word in words if _plain(word))
