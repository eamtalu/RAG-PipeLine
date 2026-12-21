"""Which tier of model each kind of work needs.

The table is the one place that says how strong a model a kind of work gets. Doubt goes up: work
the classifier could not name is answered by the strongest tier, never by a cheaper one.
"""

from __future__ import annotations

from app.agent.gateway.routes import TIERS
from app.agent.intent.decision import UNKNOWN

TIER_OF_WORK = {
    "lookup": "fast",
    "analysis": "standard",
    "diagnosis": "strong",
    "action": "standard",
    UNKNOWN: "strong",
}


def tier_for_work(work: str) -> str:
    """The tier that answers this kind of work.

    >>> tier_for_work("lookup"), tier_for_work("diagnosis"), tier_for_work("unknown")
    ('fast', 'strong', 'strong')
    """
    if work not in TIER_OF_WORK:
        raise ValueError(f"no tier is defined for the work {work!r}")
    return TIER_OF_WORK[work]


def tier_rank(tier: str) -> int:
    """Where a tier stands from weakest to strongest, for comparing two tiers.

    >>> tier_rank("fast") < tier_rank("standard") < tier_rank("strong")
    True
    """
    return TIERS.index(tier)
