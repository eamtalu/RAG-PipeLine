"""Source adapters: the code that reaches one source and returns its facts in canonical fields.

The business dictionary names an adapter on each source (`dictionary_sources.adapter`); the
metrics tool runs the one the resolver chose. An adapter knows how to reach its source and how to
check and normalise what comes back; it never decides which source serves a question (plan C10).
Chunk 413 brings the fixed-rule builder adapter; chunk N adds the full connector boundary.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Awaitable, Callable

from app.services.report_builders import fill_rate


class AdapterUnavailable(RuntimeError):
    """The source cannot answer now (contract check failed, refused, timed out): no number."""


@dataclass(frozen=True)
class AdapterResult:
    """One source's facts for a window, in the builder's canonical fields."""

    record: dict
    is_complete: bool


Adapter = Callable[[str, str, datetime, datetime], Awaitable[AdapterResult]]


async def _fill_rate_builder(customer_code: str, site: str, start: datetime,
                             end: datetime) -> AdapterResult:
    """The WMS fill-rate builder as an adapter. (tmp-live, BRI, 21 Dec) -> fill 0.9, ..."""
    try:
        report = await fill_rate.build(customer_code, start=start, end=end, site_id=site)
    except fill_rate.settle_reads.ReadProblem as problem:
        raise AdapterUnavailable(str(problem)) from None
    except fill_rate.settle_reads.UnknownSettlement as missing:
        raise AdapterUnavailable(str(missing)) from None
    return AdapterResult(record=report.to_record(), is_complete=report.is_complete)


ADAPTERS: dict[str, Adapter] = {
    "report_builder:fill_rate": _fill_rate_builder,
}


async def run(adapter: str, customer_code: str, site: str, start: datetime,
              end: datetime) -> AdapterResult:
    """Run the named adapter; an adapter the code does not have is unavailable, never guessed."""
    runner = ADAPTERS.get(adapter)
    if runner is None:
        raise AdapterUnavailable(f"no adapter {adapter!r} in this build")
    return await runner(customer_code, site, start, end)
