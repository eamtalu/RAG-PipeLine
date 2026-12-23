"""A question that names another site than the one selected (chunk 389).

The site a question reads is always the one selected in the context bar. It is never taken
from the wording, because a model that guesses the site from words can read the wrong
warehouse without anyone noticing. So when a person has Brighton selected and asks about
London, the honest reply is to say which site is selected and how to switch, before any model
runs and without any figure.

Pure functions; `app/teams_question_steps.py` `before_the_model` applies them, with routing on.
"""

from __future__ import annotations

import re
from typing import Sequence

Site = tuple[str, str]  # (site id, display name)


def other_site_named(question: str, *, selected: str, sites: Sequence[Site]) -> Site | None:
    """The first site the question names that is not the selected one, or None.

    >>> sites = (("BRI", "Brighton"), ("LON", "London"))
    >>> other_site_named("how many shorts in London today?", selected="BRI", sites=sites)
    ('LON', 'London')
    >>> other_site_named("how many shorts today?", selected="BRI", sites=sites) is None
    True
    """
    return next(
        (site for site in sites if site[0] != selected and _is_named(question, site)), None
    )


def mismatch_reply(selected: Site, other: Site) -> str:
    """The fixed reply: which site is selected, and how to ask about the other one.

    >>> mismatch_reply(("BRI", "Brighton"), ("LON", "London"))
    'You have Brighton selected. Switch to London or All sites in the site picker to ask about London.'
    """
    return (f"You have {selected[1]} selected. Switch to {other[1]} or All sites in the site "
            f"picker to ask about {other[1]}.")


def not_held_reply(other: Site) -> str:
    """The fixed reply for a site the person does not hold: no figures, before any read.

    >>> not_held_reply(("LON", "London"))
    "London is not one of your sites, so I can't answer about it here."
    """
    return f"{other[1]} is not one of your sites, so I can't answer about it here."


def _is_named(question: str, site: Site) -> bool:
    """Whether the question names the site: its name as whole words in any case, or its code
    exactly as written. A code in lower case is not matched, because a short code can be an
    ordinary word.

    ("shorts in london", ("LON", "London")) -> True ; ("shorts at LON", ...) -> True ;
    ("who is the londoner", ...) -> False ; ("is it on?", ("ON", "Ontario")) -> False
    """
    site_id, name = site
    by_name = re.search(rf"(?<!\w){re.escape(name)}(?!\w)", question, re.IGNORECASE)
    by_code = re.search(rf"(?<!\w){re.escape(site_id)}(?!\w)", question)
    return by_name is not None or by_code is not None
