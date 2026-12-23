"""A read-only vendor API adapter: pick-line events from a vendor, as fill-rate facts (chunk 414).

It proves the connector boundary with a second binding of the fill-rate metric: the same
canonical facts and formula, from another source, with no change to the classifier, the agent
registry, the orchestrator or the metric. It is the pattern a real vendor adapter follows:

- the endpoint, the vendor account and the vendor's site code are chosen by code from trusted
  tenant and site context (`connection_for`); a model never chooses them;
- pages are followed to the end; a read cut by the page or row limit is partial, never a number;
- every record is validated (fields, status, quantities, site, time) and normalised to canonical
  fields; a record seen twice counts once, and two different versions of one record refuse;
- the response's freshness (`as_of`) and history (`history_from`) are reported to the gate.

No vendor is configured in this build: `connection_for` holds no account, so the adapter answers
"no vendor account" until a reviewed connection with credentials from the server's secret store
is added. Credentials never reach the model or the trace.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import Mapping, Protocol

from app.services.report_builders import FILL_RATE_BUILDER, fill_rate
from app.services.source_adapters.canonical import (
    FILL_RATE_CONTRACT,
    FILL_RATE_OUTPUTS,
    pick_line,
)
from app.services.source_adapters.contract import (
    AdapterSpec,
    AdapterUnavailable,
    SourceFacts,
    SourceLimits,
    SourceRequest,
)

PICK_LINES = "vendor_api:pick_lines"
VERSION = "pick_lines.2"
#: the one approved read-only operation
ENDPOINT = "/pick-lines"
LIMITS = SourceLimits(timeout_seconds=20, max_pages=20, max_rows=20_000,
                      max_staleness=timedelta(hours=6))
#: the vendor's statuses this mapping knows; any other refuses the read
STATUSES = frozenset({"PICKED_FULL", "PICKED_SHORT", "PICKED_OVER", "AWAITING"})
FIELDS = ("line_id", "status", "ordered_qty", "picked_qty", "uom", "site", "company",
          "warehouse", "completed_at")


class VendorClient(Protocol):
    """A read-only HTTP client for one vendor, holding its credentials server-side."""

    async def get(self, endpoint: str, params: Mapping[str, str], *, max_bytes: int) -> bytes:
        """The raw body of one GET of an approved endpoint, read no further than one byte past
        `max_bytes`, so an oversized response is never held whole or decoded."""


@dataclass(frozen=True)
class VendorConnection:
    """The vendor client, account and site code for one tenant's site, from trusted context."""

    client: VendorClient
    account: str
    vendor_site: str
    #: the warehouse codes the account's data covers, from the trusted site mapping; a scope
    #: pair of another warehouse is never read through it (second review of step N)
    warehouses: frozenset[str] = frozenset()
    #: whether the vendor filters by exact (company, warehouse) pairs; one that cannot is read
    #: only for a scope of every company of every warehouse the account covers (third review)
    filters_by_pair: bool = False


def connection_for(customer_code: str, site_id: str) -> VendorConnection | None:
    """The vendor connection of a tenant's site; none is configured in this build."""
    return None


async def _fetch(request: SourceRequest) -> SourceFacts:
    """The vendor's pick lines for the window as fill-rate facts.

    (3 pages: short 10/8, over 10/12, awaiting) -> fill 0.9, one unknown line ; (21 pages) ->
    partial ; (no account) -> no_vendor_account
    """
    # Step 1: Resolve the account and site from trusted context, because a model must never
    # choose a vendor account or a site.
    connection = connection_for(request.customer_code, request.site)
    if connection is None:
        raise AdapterUnavailable("no_vendor_account",
                                 f"no vendor account for {request.site}")
    # Step 2: Bind the whole scope into the read before anything is fetched: the site, and the
    # companies when the scope holds only some of the warehouse's, because the vendor's data of
    # another company under the same warehouse must never be counted.
    pairs = _pairs(request, connection)
    is_whole_account = pairs == {(None, warehouse) for warehouse in connection.warehouses}
    if not is_whole_account and not connection.filters_by_pair:
        raise AdapterUnavailable("scope_unenforceable",
                                 "the vendor cannot limit the read to the scope's pairs")
    scope = {"account": connection.account, "site": connection.vendor_site,
             "from": request.start.isoformat(), "to": request.end.isoformat(),
             **({} if is_whole_account else {"pairs": _pair_filter(pairs)})}
    # Step 3: Follow the pages to the end within the limits, all from one snapshot, otherwise a
    # cut read would be a smaller number and pages of two snapshots one wrong number.
    lines: dict[tuple, fill_rate.PickLineFact] = {}
    cursor, snapshot, records = None, None, 0
    for _ in range(LIMITS.max_pages):
        body = await _get(connection, {**scope, **({"cursor": cursor} if cursor else {})})
        as_of, history_from, items, cursor = _page(body)
        if snapshot is not None and snapshot != (as_of, history_from):
            raise AdapterUnavailable("contract_broken", "pages from different snapshots")
        snapshot = (as_of, history_from)
        # every record counts against the budget before it is processed, repeats included
        records += len(items)
        if records > LIMITS.max_rows:
            raise AdapterUnavailable("partial", f"more than {LIMITS.max_rows} records")
        for item in items:
            key, fact = _normalise(item, connection.vendor_site, pairs, request, as_of)
            _keep_once(lines, key, fact)
        if cursor is None:
            break
    else:
        raise AdapterUnavailable("partial", f"more than {LIMITS.max_pages} pages")
    # Step 4: Apply the metric's one formula to the canonical lines.
    report = fill_rate.report_from_lines([fact for fact, _ in lines.values()],
                                         site_id=request.site,
                                         start=request.start, end=request.end,
                                         source="vendor_api")
    return SourceFacts(record=report.to_record(), is_complete=report.is_complete,
                       fresh_at=as_of, covered_to=as_of,
                       covered_from=datetime.combine(history_from, time.min,
                                                     tzinfo=request.start.tzinfo))


async def _get(connection: VendorConnection, params: Mapping[str, str]) -> bytes:
    """One page's raw body within the byte limit; any failure of the transport is a plain
    refusal naming only its kind, because its message could carry a host or a credential."""
    try:
        body = await connection.client.get(ENDPOINT, params, max_bytes=LIMITS.max_bytes)
    except Exception as failed:  # noqa: BLE001 - the transport boundary: every failure refuses
        # even a refusal the transport raised itself keeps none of its words (third review)
        raise AdapterUnavailable("upstream_failed", type(failed).__name__) from None
    if not isinstance(body, (bytes, bytearray)):
        raise AdapterUnavailable("contract_broken", "the transport did not return a body")
    if len(body) > LIMITS.max_bytes:
        raise AdapterUnavailable("partial", f"a response over {LIMITS.max_bytes} bytes")
    return bytes(body)


def _page(body: bytes) -> tuple[datetime, date, list, str | None]:
    """One page's freshness, history start, records and next cursor, or contract_broken. The
    cursor must be given: null for the last page, a non-empty text otherwise, because a page
    whose cursor is missing would end the read early and look complete."""
    try:
        # decimals are read exactly: a float would round a millionth shortage away
        page = json.loads(body, parse_float=Decimal)
        as_of = _instant(page["as_of"])
        history_from = date.fromisoformat(str(page["history_from"]))
        items, cursor = page["items"], page["next_cursor"]
    except (KeyError, TypeError, ValueError):
        raise AdapterUnavailable(
            "contract_broken", "a page lacks as_of, history_from, items or next_cursor") from None
    if not isinstance(items, list) or not (cursor is None or (isinstance(cursor, str) and cursor)):
        raise AdapterUnavailable("contract_broken", "a page's items or cursor have a wrong type")
    return as_of, history_from, items, cursor


def _pairs(request: SourceRequest,
           connection: VendorConnection) -> frozenset[tuple[str | None, str]]:
    """The exact (company, warehouse) pairs the scope reads; a warehouse read for every company
    replaces its company entries. The warehouses must be ones the account covers, by the
    trusted site mapping, not by name.

    (((701, BRX),), account of BRX and BRY) -> {(701, BRX)} ; (((None, BRX), (701, BRX))) ->
    {(None, BRX)} ; (((701, LON),)) -> scope_unenforceable
    """
    if not request.places or any(warehouse not in connection.warehouses
                                 for _, warehouse in request.places):
        raise AdapterUnavailable("scope_unenforceable",
                                 "the scope's warehouses are not the account's")
    every_company = {warehouse for company, warehouse in request.places if company is None}
    return frozenset((None if warehouse in every_company else str(company), warehouse)
                     for company, warehouse in request.places)


def _pair_filter(pairs) -> str:
    """The pairs as the vendor's filter: a JSON list of [company, warehouse], null for every
    company, so a code holding a comma or a colon keeps its meaning (fourth review of step N).

    >>> _pair_filter({("701", "BRY"), ("701", "North, Annex"), (None, "LON")})
    '[["701", "BRY"], ["701", "North, Annex"], [null, "LON"]]'
    """
    ordered = sorted(pairs, key=lambda pair: (pair[0] is None, pair[0] or "", pair[1]))
    return json.dumps([[company, warehouse] for company, warehouse in ordered])


def _in_scope(pairs, company, warehouse) -> bool:
    """Whether a record's company and warehouse are a pair of the scope."""
    return (company, warehouse) in pairs or (None, warehouse) in pairs


def _normalise(item, vendor_site: str, pairs: frozenset, request: SourceRequest,
               as_of: datetime) -> tuple[tuple, tuple[fill_rate.PickLineFact, datetime]]:
    """One vendor record as a canonical pick line, or contract_broken.

    ({line L1, PICKED_SHORT, ordered 10, picked 8, V-BRI, 701, 21 Dec 02:00}) -> ("L1",
    10 / 8) ; ({status AWAITING, ordered null}) -> expected None (unknown) ; (PICKED_FULL with
    8 of 10) -> refused
    """
    # Step 1: Check identity, status and scope, because a record the definition does not
    # describe, or one outside the scope, must refuse the read rather than be counted.
    if not isinstance(item, Mapping) or any(name not in item for name in FIELDS):
        raise AdapterUnavailable("contract_broken", "a record lacks a field")
    if not isinstance(item["line_id"], str) or not item["line_id"]:
        raise AdapterUnavailable("contract_broken", "a record has no line id")
    if not isinstance(item["status"], str) or item["status"] not in STATUSES:
        raise AdapterUnavailable("contract_broken", "a record has an unknown status")
    if item["site"] != vendor_site:
        raise AdapterUnavailable("contract_broken", "a record of another site")
    if not _in_scope(pairs, item["company"], item["warehouse"]):
        raise AdapterUnavailable("contract_broken", "a record outside the scope's pairs")
    try:
        at = _instant(item["completed_at"])
    except (TypeError, ValueError):
        raise AdapterUnavailable("contract_broken", "a record time is not a time with a zone")
    if not request.start <= at < request.end:
        raise AdapterUnavailable("contract_broken", "a record outside the window")
    # a record after the response's own watermark contradicts it (second review of step N)
    if at > as_of:
        raise AdapterUnavailable("contract_broken", "a record after the data's as-of time")
    # Step 2: Normalise the quantities and hold the status to them, so a vendor record that
    # says "picked in full" with 8 of 10 never counts as fulfilled.
    is_unknown = item["status"] == "AWAITING" or item["ordered_qty"] is None
    fact = pick_line(None if is_unknown else item["ordered_qty"], item["picked_qty"],
                     item["uom"])
    if fact.expected is not None and not _status_fits(item["status"], fact.expected,
                                                      fact.picked):
        raise AdapterUnavailable("contract_broken", "a record's status contradicts its quantities")
    # the completion time is part of the record: a repeat at another time is another version
    return (item["company"], item["warehouse"], item["line_id"]), (fact, at)


def _status_fits(status: str, expected: Decimal, picked: Decimal) -> bool:
    """Whether the vendor's status agrees with the quantities.

    >>> _status_fits("PICKED_FULL", Decimal(10), Decimal(8)), _status_fits("PICKED_SHORT",
    ...     Decimal(10), Decimal(8))
    (False, True)
    """
    return {"PICKED_FULL": picked == expected, "PICKED_SHORT": picked < expected,
            "PICKED_OVER": picked > expected}.get(status, False)


def _keep_once(lines: dict, key: tuple, fact: tuple) -> None:
    """Keep one record per (company, warehouse, line id), the vendor's identity rule: line ids
    are unique within a warehouse only; a differing repeat refuses (fourth review of step N)."""
    if lines.setdefault(key, fact) != fact:
        raise AdapterUnavailable("contract_broken", "two versions of one record")


def _instant(value) -> datetime:
    """A time with a zone; a time without one is refused, never guessed."""
    instant = datetime.fromisoformat(str(value))
    if instant.tzinfo is None:
        raise ValueError("no time zone")
    return instant


SPEC = AdapterSpec(name=PICK_LINES, version=VERSION, kinds=("api",), outputs=FILL_RATE_OUTPUTS,
                   contract=FILL_RATE_CONTRACT, limits=LIMITS, fetch=_fetch,
                   computes=FILL_RATE_BUILDER)
