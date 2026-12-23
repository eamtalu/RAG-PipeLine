"""The WMS fill-rate builder as a source adapter (chunk 413, behind the gate since chunk 414)."""

from __future__ import annotations

from app.services.report_builders import FILL_RATE_BUILDER, fill_rate
from app.services.source_adapters.canonical import FILL_RATE_CONTRACT, FILL_RATE_OUTPUTS
from app.services.source_adapters.contract import (
    AdapterSpec,
    AdapterUnavailable,
    SourceFacts,
    SourceLimits,
    SourceRequest,
    SourceRows,
)

NAME = "report_builder:fill_rate"
#: changes when the builder's reading or its approved rules change
VERSION = "fill_rate.2"


async def _fetch(request: SourceRequest) -> SourceFacts:
    """The builder's report of the scope's (company, warehouse) pairs, in canonical fields.

    (tmp-live, BRI, ((701, BRI),), 21 Dec) -> fill 0.9 of company 701's Brighton lines only ;
    (the settlement's rules were edited) -> AdapterUnavailable("refused")
    """
    try:
        report = await fill_rate.build(request.customer_code, start=request.start,
                                       end=request.end, site_id=request.site,
                                       places=request.places,
                                       session_factory=request.session_factory)
    except (fill_rate.settle_reads.ReadProblem, fill_rate.settle_reads.UnknownSettlement) as no:
        raise AdapterUnavailable("refused", str(no)) from None
    # the settlement keeps no ingestion watermark, so the data's age is not claimed: the gate
    # records when the read ran, and the answer says "read at", never "data as of"
    return SourceFacts(record=report.to_record(), is_complete=report.is_complete)


async def _rows(request: SourceRequest, which: str, limit: int) -> SourceRows:
    """The report and its supporting pick lines from one snapshot of the builder.

    (BRI 21 Dec, "short", 50) -> the facts and [the bread line 10/8], total 1
    """
    try:
        report, rows, total = await fill_rate.build_with_rows(
            request.customer_code, start=request.start, end=request.end, site_id=request.site,
            places=request.places, which=which, limit=limit,
            session_factory=request.session_factory)
    except (fill_rate.settle_reads.ReadProblem, fill_rate.settle_reads.UnknownSettlement) as no:
        raise AdapterUnavailable("refused", str(no)) from None
    return SourceRows(facts=SourceFacts(record=report.to_record(),
                                        is_complete=report.is_complete),
                      rows=tuple(rows), total=total)


FILL_RATE = AdapterSpec(
    name=NAME, version=VERSION, kinds=("builder", "database"), outputs=FILL_RATE_OUTPUTS,
    contract=FILL_RATE_CONTRACT, limits=SourceLimits(timeout_seconds=30), fetch=_fetch,
    rows=_rows, computes=FILL_RATE_BUILDER)
