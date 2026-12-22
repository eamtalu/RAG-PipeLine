"""Source adapters: the code that reaches one source and returns its facts in canonical fields.

The business dictionary names an adapter on each source (`dictionary_sources.adapter`); the
metrics tool runs the one the resolver chose. An adapter knows how to reach its source and how to
check and normalise what comes back; it never decides which source serves a question (plan C10).

Every adapter is run through one gate, `run_spec` (chunk 414): its time limit, the contract check
of its canonical fields, coverage of the window and freshness. A read that fails any of them is
`AdapterUnavailable` with a stable reason, never a number. The adapters this build has:

- `report_builder:fill_rate` (`builder.py`): the WMS fill-rate builder;
- `vendor_api:pick_lines` (`vendor_api.py`): a read-only vendor API of pick-line events;
- approved database queries are built with `database.spec_of` and listed here when reviewed.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from decimal import InvalidOperation
from typing import Callable

from sqlalchemy.exc import SQLAlchemyError

from app.services.source_adapters import builder, vendor_api
from app.services.source_adapters.contract import (
    AdapterResult,
    AdapterSpec,
    AdapterUnavailable,
    Places,
    SourceRequest,
)

__all__ = ["ADAPTERS", "ADAPTER_KINDS", "ADAPTER_OUTPUTS", "AdapterResult",
           "AdapterUnavailable", "run", "run_spec", "supplies"]

#: how far ahead of our clock a source's watermark may be before it is not believed
CLOCK_TOLERANCE = timedelta(minutes=2)

ADAPTERS: dict[str, AdapterSpec] = {spec.name: spec for spec in (builder.FILL_RATE,
                                                                 vendor_api.SPEC)}
#: the kinds of source each adapter may back, so a source labelled "api" can never read the WMS
#: and present it as the vendor's (second review of step M)
ADAPTER_KINDS: dict[str, tuple[str, ...]] = {name: spec.kinds for name, spec in ADAPTERS.items()}
#: the canonical outputs each adapter supplies; a mapping is published only to an adapter that
#: supplies its metric's output (review of step M)
ADAPTER_OUTPUTS: dict[str, tuple[str, ...]] = {
    name: spec.outputs for name, spec in ADAPTERS.items()}


def supplies(adapter: str, output: str) -> bool:
    """Whether this build has the adapter and it supplies the output.

    >>> supplies("report_builder:fill_rate", "fill_rate"), supplies("mock_api:x", "fill_rate")
    (True, False)
    """
    return adapter in ADAPTERS and output in ADAPTER_OUTPUTS.get(adapter, ())


async def run(adapter: str, customer_code: str, site: str, places: Places, start: datetime,
              end: datetime, *, session_factory: Callable,
              now: datetime | None = None) -> AdapterResult:
    """Run the named adapter through the gate, with the caller's sessions (the person's scoped
    reader); an adapter the code does not have is unavailable, never guessed."""
    spec = ADAPTERS.get(adapter)
    if spec is None:
        raise AdapterUnavailable("no_adapter", f"no adapter {adapter!r} in this build")
    request = SourceRequest(customer_code=customer_code, site=site, places=places, start=start,
                            end=end, now=now or datetime.now(timezone.utc),
                            session_factory=session_factory)
    return await run_spec(spec, request)


async def run_spec(spec: AdapterSpec, request: SourceRequest) -> AdapterResult:
    """One adapter's read that passed the gate, or AdapterUnavailable with its reason.

    (a read within its time, contract, coverage and freshness) -> its facts and version ;
    (a share of 1.3) -> contract_broken ; (data 2 days old, 6 hours allowed) -> stale
    """
    # Step 1: Refuse a window that has not started before reading, because no source can hold
    # facts for it and an empty read would look like zero (first review of step N).
    if request.start >= request.now:
        raise AdapterUnavailable("future_window", "the period has not started")
    # Step 2: Bound the read's time, and turn any failure of the source into a plain refusal,
    # so that a slow, broken or malformed source never escapes as an error or a number. The
    # detail names only the kind of failure: a message could carry a host or a token.
    try:
        facts = await asyncio.wait_for(spec.fetch(request), spec.limits.timeout_seconds)
    except AdapterUnavailable:
        raise
    except TimeoutError:
        raise AdapterUnavailable(
            "timed_out", f"{spec.name} gave no answer in {spec.limits.timeout_seconds:g} s"
        ) from None
    except (ConnectionError, OSError, SQLAlchemyError) as failed:
        raise AdapterUnavailable("upstream_failed",
                                 f"{spec.name}: {type(failed).__name__}") from None
    except (TypeError, ValueError, KeyError, AttributeError, InvalidOperation) as malformed:
        raise AdapterUnavailable("contract_broken",
                                 f"{spec.name}: malformed ({type(malformed).__name__})") from None
    # Step 3: Check the canonical fields, because a changed schema or response must block the
    # mapping rather than give a wrong number.
    try:
        spec.contract.check(facts.record)
    except (TypeError, ValueError, KeyError, InvalidOperation) as malformed:
        # arithmetic on a malformed record stays inside the refusal path
        raise AdapterUnavailable("contract_broken",
                                 f"{spec.name}: malformed ({type(malformed).__name__})") from None
    # a watermark ahead of our clock is not believed: it would make any data look fresh
    latest = request.now + CLOCK_TOLERANCE
    if any(at and at > latest for at in (facts.fresh_at, facts.covered_to)):
        raise AdapterUnavailable("contract_broken", f"{spec.name} reports a time in the future")
    # Step 4: Refuse a window the source holds no history for, because a current status does
    # not establish yesterday's history. A closed window must be covered to its end; a window
    # still running (today) is served through the source's watermark, which must reach into
    # the window (a watermark from before midnight is no coverage of today, not a zero) and
    # which step 5 holds to the freshness limit.
    is_closed = request.end <= request.now
    falls_short = facts.covered_to is not None and (
        facts.covered_to < request.end if is_closed else facts.covered_to <= request.start)
    if (facts.covered_from and facts.covered_from > request.start) or falls_short:
        raise AdapterUnavailable("no_history", f"{spec.name} does not cover the whole window")
    # Step 5: Refuse stale data rather than give it as current.
    limit = spec.limits.max_staleness
    if limit is not None and (facts.fresh_at is None or request.now - facts.fresh_at > limit):
        raise AdapterUnavailable("stale", f"{spec.name} data is older than {limit}")
    return AdapterResult(record=facts.record, is_complete=facts.is_complete, adapter=spec.name,
                         adapter_version=spec.version, read_at=request.now,
                         fresh_at=facts.fresh_at,
                         covered_from=facts.covered_from, covered_to=facts.covered_to)
