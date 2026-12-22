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

from sqlalchemy import func, or_, select

from app.config.database import async_session
from app.persistence.models.business_dictionary import (
    DictionaryMapping,
    DictionaryMetric,
    DictionarySource,
    DictionaryTerm,
)
from app.services.business_dictionary import mappings
from app.services.business_dictionary import metrics
from app.services.business_dictionary.metrics import Metric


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


async def resolve(metric: str, *, customer_code: str, site: str,
                  allowed_sites: tuple[str, ...], start: date, end: date,
                  session_factory: Callable = async_session) -> Resolution:
    """The published definition and source for a metric, named by id or words, at a site the
    person may see.

    (fill_rate, tmp-live, BRI in scope, 21 Dec) -> Resolution(fill_rate v1, wms, mapping v1) ;
    ("Fill-Rate") -> the published version that owns those words ; (LON not in scope) ->
    Unsupported not_in_scope
    """
    # Step 1: Check the site first, so a site the person may not see never reaches a source.
    if site not in allowed_sites:
        raise Unsupported("not_in_scope", f"{site} is not one of the person's sites")
    async with session_factory() as db:
        # Step 2: One read-only snapshot for the words, the version and the mappings, so a
        # publication in between can never pair one version's words with another's mappings
        # (review of step M).
        await db.connection(execution_options={"isolation_level": "REPEATABLE READ",
                                               "postgresql_readonly": True})
        row = await _published_metric(db, metric)
        if row is None:
            raise Unsupported("no_published_metric", metric)
        # Step 3: Keep the mappings approved for this very version that cover the site and the
        # whole window, ordered by precedence in SQL, so no cutoff can drop the winner.
        covering = _covering(customer_code, row.metric_key, row.version, site, start, end)
        count = await db.scalar(select(func.count()).select_from(covering.subquery()))
        best = (await db.execute(covering.order_by(DictionaryMapping.precedence,
                                                   DictionaryMapping.source_key)
                                 .limit(2))).all()
    if not best:
        raise Unsupported("no_coverage", f"no published mapping covers {site} {start}..{end}")
    if len(best) == 2 and best[0][0].precedence == best[1][0].precedence:
        raise Unsupported("ambiguous_precedence",
                          f"{[m.source_key for m, _ in best]} share precedence "
                          f"{best[0][0].precedence}")
    chosen, adapter = best[0]
    return Resolution(metric=metrics._metric(row), source_key=chosen.source_key, adapter=adapter,
                      mapping_version=chosen.version,
                      rule=f"precedence {chosen.precedence} of {count} covering mappings")


async def _published_metric(db, metric: str) -> DictionaryMetric | None:
    """The published version named by its key, else by one of its words, in this snapshot."""
    row = await db.scalar(select(DictionaryMetric).where(
        DictionaryMetric.metric_key == metric, DictionaryMetric.status == metrics.PUBLISHED))
    if row is not None:
        return row
    return await db.scalar(
        select(DictionaryMetric)
        .join(DictionaryTerm, (DictionaryTerm.metric_key == DictionaryMetric.metric_key)
              & (DictionaryTerm.version == DictionaryMetric.version))
        .where(DictionaryTerm.term == metrics.normalise(metric),
               DictionaryMetric.status == metrics.PUBLISHED))


def _covering(customer_code: str, metric_key: str, version: int, site: str, start: date,
              end: date):
    """The published mappings of this metric version covering the site and the whole window."""
    m = DictionaryMapping
    return (select(m, DictionarySource.adapter)
            .join(DictionarySource, DictionarySource.source_key == m.source_key)
            .where(m.customer_code == customer_code, m.metric_key == metric_key,
                   m.metric_version == version, m.status == metrics.PUBLISHED,
                   or_(m.sites.is_(None), m.sites.contains([site])),
                   or_(m.covers_from.is_(None), m.covers_from <= start),
                   or_(m.covers_to.is_(None), m.covers_to >= end)))


def _covers(view: mappings.MappingView, site: str, start: date, end: date) -> bool:
    """Whether the mapping covers the site and the whole window."""
    if view.sites is not None and site not in view.sites:
        return False
    if view.covers_from is not None and start < view.covers_from:
        return False
    return view.covers_to is None or end <= view.covers_to
