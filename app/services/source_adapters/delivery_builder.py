"""The delivery performance builder as a source adapter (chunk 422), behind the same gate as every
adapter: its time limit and the contract check of its canonical fields.

The figures are the at-risk rules' (`report_builders.delivery_performance`): on time = fine of
the judged deliveries, went = fine and held of them, unknown counted beside. The window's local
days are the request's [start, end) instants in the customer's time zone.
"""

from __future__ import annotations

from datetime import timedelta

from app.services.report_builders import DELIVERY_PERFORMANCE_BUILDER
from app.services.report_builders import delivery_performance as dp
from app.services.source_adapters.contract import (
    AdapterSpec,
    FactContract,
    FieldRule,
    SourceFacts,
    SourceLimits,
    SourceRequest,
)

NAME = "report_builder:delivery_performance"
#: changes when the builder's reading or its rules change
VERSION = "delivery_performance.1"
#: the figures a delivery performance source supplies
DELIVERY_OUTPUTS = ("on_time_rate", "went_rate")
#: how far a rate may differ from the one its counts give (float rounding only)
TOLERANCE = 1e-9


def _record_agrees(record: dict) -> str | None:
    """Why the record disagrees with itself, or None: the judged count is fine, held and missed
    added up, and each rate is the one its counts give.

    >>> good = {"fine": 104, "held": 25, "missed": 14, "unknown": 3, "judged": 143,
    ...         "on_time_rate": 104 / 143, "went_rate": 129 / 143}
    >>> _record_agrees(good), _record_agrees({**good, "judged": 146})
    (None, 'the judged deliveries are not fine, held and missed added up')
    >>> _record_agrees({**good, "went_rate": 0.5})
    'went_rate disagrees with its counts'
    """
    if record["judged"] != record["fine"] + record["held"] + record["missed"]:
        return "the judged deliveries are not fine, held and missed added up"
    implied = dict(zip(DELIVERY_OUTPUTS, dp.rates(fine=record["fine"], held=record["held"],
                                                  missed=record["missed"])))
    for name, want in implied.items():
        given = record[name]
        is_endpoint = given in (0.0, 1.0) or want in (0.0, 1.0)
        allowance = 0.0 if is_endpoint else TOLERANCE
        if (given is None) != (want is None) or (
                given is not None and abs(given - want) > allowance):
            return f"{name} disagrees with its counts"
    return None


DELIVERY_CONTRACT = FactContract(
    fields={
        "on_time_rate": FieldRule("rate", is_nullable=True),
        "went_rate": FieldRule("rate", is_nullable=True),
        "fine": FieldRule("count"),
        "held": FieldRule("count"),
        "missed": FieldRule("count"),
        "unknown": FieldRule("count"),
        "judged": FieldRule("count"),
    },
    consistency=_record_agrees,
    # unknown deliveries are counted beside the figures by definition, never a gap in them
    completeness=lambda record: True,
)


async def _fetch(request: SourceRequest) -> SourceFacts:
    """The builder's report of the scope's (company, warehouse) pairs over the request's days.

    (tmp-live, BRI, ((701, BRI),), 21 Dec 00:00 .. 28 Dec 00:00 local) -> 21-27 Dec, 701's
    Brighton deliveries
    """
    first, last = request.start.date(), (request.end - timedelta(microseconds=1)).date()
    report = await dp.build(request.customer_code, start=first, end=last, site_id=request.site,
                            places=request.places, session_factory=request.session_factory)
    return SourceFacts(record=report.to_record(), is_complete=True)


DELIVERY_PERFORMANCE = AdapterSpec(
    name=NAME, version=VERSION, kinds=("builder",), outputs=DELIVERY_OUTPUTS,
    contract=DELIVERY_CONTRACT, limits=SourceLimits(timeout_seconds=30), fetch=_fetch,
    computes=DELIVERY_PERFORMANCE_BUILDER)
