"""The handheld offline builder as a source adapter (chunk 423), behind the same gate as every
adapter: its time limit and the contract check of its canonical fields.

The figures are the Scanners page rules' (`report_builders.handheld_offline`): the scanners' own
cut-off minutes and the site-wide outages over the request's [start, end) instants. A data space
with no handheld telemetry gives no figure, never 0.
"""

from __future__ import annotations

from app.services.report_builders import HANDHELD_OFFLINE_BUILDER
from app.services.report_builders import handheld_offline as ho
from app.services.source_adapters.contract import (
    AdapterSpec,
    FactContract,
    FieldRule,
    SourceFacts,
    SourceLimits,
    SourceRequest,
)

NAME = "report_builder:handheld_offline"
#: changes when the builder's reading or its rules change
VERSION = "handheld_offline.1"
#: the figures a handheld offline source supplies
HANDHELD_OUTPUTS = ("offline_minutes", "site_wide_outages")


def _record_agrees(record: dict) -> str | None:
    """Why the record disagrees with itself, or None: the minutes are the scanners' own minutes
    added up, the outages are the ones listed, and no telemetry means no figure.

    >>> good = {"has_data": True, "offline_minutes": 28, "site_wide_outages": 1,
    ...         "devices": [{"local_minutes": 28}], "outages": [{"minutes": 10}]}
    >>> _record_agrees(good), _record_agrees({**good, "offline_minutes": 30})
    (None, "offline_minutes is not the scanners' own minutes added up")
    >>> _record_agrees({**good, "has_data": False})
    'a figure is given with no handheld telemetry'
    """
    if not record["has_data"]:
        if record["offline_minutes"] is not None or record["site_wide_outages"] is not None:
            return "a figure is given with no handheld telemetry"
        return None
    if record["offline_minutes"] != sum(d["local_minutes"] for d in record["devices"]):
        return "offline_minutes is not the scanners' own minutes added up"
    if record["site_wide_outages"] != len(record["outages"]):
        return "site_wide_outages is not the outages listed"
    return None


HANDHELD_CONTRACT = FactContract(
    fields={
        "offline_minutes": FieldRule("count", is_nullable=True),
        "site_wide_outages": FieldRule("count", is_nullable=True),
        "devices_cut_off": FieldRule("count"),
    },
    consistency=_record_agrees,
    completeness=lambda record: bool(record["is_complete"]),
)


async def _fetch(request: SourceRequest) -> SourceFacts:
    """The builder's report of the scope's warehouses over the request's instants.

    (acme-test, BRI, ((940, BRI),), 21 Dec 00:00 .. 28 Dec 00:00 local) -> Brighton's scanners
    """
    report = await ho.build(request.customer_code, start=request.start, end=request.end,
                            site_id=request.site, places=request.places,
                            session_factory=request.session_factory)
    record = report.to_record()
    return SourceFacts(record=record, is_complete=bool(record["is_complete"]))


HANDHELD_OFFLINE = AdapterSpec(
    name=NAME, version=VERSION, kinds=("builder",), outputs=HANDHELD_OUTPUTS,
    contract=HANDHELD_CONTRACT, limits=SourceLimits(timeout_seconds=30), fetch=_fetch,
    computes=HANDHELD_OFFLINE_BUILDER)
