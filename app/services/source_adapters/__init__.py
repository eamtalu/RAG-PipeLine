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


Places = tuple[tuple[str | None, str], ...]
Adapter = Callable[..., Awaitable[AdapterResult]]


async def _fill_rate_builder(customer_code: str, site: str, places: Places, start: datetime,
                             end: datetime, *, session_factory: Callable) -> AdapterResult:
    """The WMS fill-rate builder as an adapter, read by the scope's (company, warehouse) pairs.

    (tmp-live, BRI, ((701, BRI),), 21 Dec) -> fill 0.9 of company 701's Brighton lines only
    """
    try:
        report = await fill_rate.build(customer_code, start=start, end=end, site_id=site,
                                       places=places, session_factory=session_factory)
    except fill_rate.settle_reads.ReadProblem as problem:
        raise AdapterUnavailable(str(problem)) from None
    except fill_rate.settle_reads.UnknownSettlement as missing:
        raise AdapterUnavailable(str(missing)) from None
    return AdapterResult(record=report.to_record(), is_complete=report.is_complete)


ADAPTERS: dict[str, Adapter] = {
    "report_builder:fill_rate": _fill_rate_builder,
}
#: the kinds of source each adapter may back, so a source labelled "api" can never read the WMS
#: and present it as the vendor's (second review of step M)
ADAPTER_KINDS: dict[str, tuple[str, ...]] = {
    "report_builder:fill_rate": ("builder", "database"),
}
#: the canonical outputs each adapter supplies; a mapping is published only to an adapter that
#: supplies its metric's output (review of step M)
ADAPTER_OUTPUTS: dict[str, tuple[str, ...]] = {
    "report_builder:fill_rate": ("fill_rate", "lines_in_full_rate", "units_short", "short_lines"),
}


def supplies(adapter: str, output: str) -> bool:
    """Whether this build has the adapter and it supplies the output.

    >>> supplies("report_builder:fill_rate", "fill_rate"), supplies("mock_api:x", "fill_rate")
    (True, False)
    """
    return adapter in ADAPTERS and output in ADAPTER_OUTPUTS.get(adapter, ())


async def run(adapter: str, customer_code: str, site: str, places: Places, start: datetime,
              end: datetime, *, session_factory: Callable) -> AdapterResult:
    """Run the named adapter through the caller's sessions (the person's scoped reader); an
    adapter the code does not have is unavailable, never guessed."""
    runner = ADAPTERS.get(adapter)
    if runner is None:
        raise AdapterUnavailable(f"no adapter {adapter!r} in this build")
    return await runner(customer_code, site, places, start, end, session_factory=session_factory)
