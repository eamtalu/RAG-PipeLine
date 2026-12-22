"""The semantic resolver: which published source serves a metric for a site and window (plan C10).

Code, not a model. For a published metric, a site the person may see and a window, it picks the
one published mapping that covers the site and the whole window, by the lowest precedence number;
the same inputs always give the same source (owner, 22 Dec 2026, Q1 a, Q3 a). Anything else is a
reason, never a number:

- `no_published_metric`: no published definition of that metric;
- `not_in_scope`: the site is not one the person may see, checked before any source is looked at;
- `no_coverage`: no published mapping covers that site for the whole window;
- `ambiguous_precedence`: two covering mappings share the lowest precedence, a configuration
  error that is refused rather than guessed.

Sources are never combined here: combining needs an approved identity and deduplication rule,
which no mapping carries yet.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Callable

from app.config.database import async_session
from app.services.business_dictionary import mappings
from app.services.business_dictionary.metrics import Metric, published


class Unsupported(LookupError):
    """The metric cannot be served for this site and window; `reason` says why."""

    def __init__(self, reason: str, detail: str = ""):
        super().__init__(f"{reason}: {detail}" if detail else reason)
        self.reason = reason


@dataclass(frozen=True)
class Resolution:
    """The definition and the source chosen, recorded with every fact (C6)."""

    metric: Metric
    source_key: str
    adapter: str
    mapping_version: int
    #: why this source, in words for the trace: "precedence 1 of 2 covering mappings"
    rule: str


def choose(views: list[mappings.MappingView], *, site: str, start: date,
           end: date) -> mappings.MappingView:
    """The one mapping that serves the site over [start, end]; Unsupported when none or a tie.

    ([wms p1, vendor p2], BRI) -> wms ; ([wms for LON only], BRI) -> no_coverage ;
    ([wms p1, vendor p1]) -> ambiguous_precedence
    """
    covering = [v for v in views if _covers(v, site, start, end)]
    if not covering:
        raise Unsupported("no_coverage", f"no published mapping covers {site} {start}..{end}")
    lowest = min(v.precedence for v in covering)
    best = sorted((v for v in covering if v.precedence == lowest), key=lambda v: v.source_key)
    if len(best) > 1:
        raise Unsupported("ambiguous_precedence",
                          f"{[v.source_key for v in best]} share precedence {lowest}")
    return best[0]


async def resolve(metric_key: str, *, customer_code: str, site: str,
                  allowed_sites: tuple[str, ...], start: date, end: date,
                  session_factory: Callable = async_session) -> Resolution:
    """The published definition and source for a metric at a site the person may see.

    (fill_rate, tmp-live, BRI in scope, 21 Dec) -> Resolution(fill_rate v1, wms, mapping v1) ;
    (LON not in scope) -> Unsupported not_in_scope
    """
    # Step 1: Check the site first, so a site the person may not see never reaches a source.
    if site not in allowed_sites:
        raise Unsupported("not_in_scope", f"{site} is not one of the person's sites")
    # Step 2: The served definition; a draft, retired or blocked one serves nothing.
    metric = await published(metric_key, session_factory=session_factory)
    if metric is None:
        raise Unsupported("no_published_metric", metric_key)
    # Step 3: Choose among the customer's published mappings by precedence.
    views = await mappings.published_views(customer_code, metric_key,
                                           session_factory=session_factory)
    chosen = choose(views, site=site, start=start, end=end)
    covering = sum(1 for v in views if _covers(v, site, start, end))
    return Resolution(metric=metric, source_key=chosen.source_key, adapter=chosen.adapter,
                      mapping_version=chosen.version,
                      rule=f"precedence {chosen.precedence} of {covering} covering mappings")


def _covers(view: mappings.MappingView, site: str, start: date, end: date) -> bool:
    """Whether the mapping covers the site and the whole window."""
    if view.sites is not None and site not in view.sites:
        return False
    if view.covers_from is not None and start < view.covers_from:
        return False
    return view.covers_to is None or end <= view.covers_to
