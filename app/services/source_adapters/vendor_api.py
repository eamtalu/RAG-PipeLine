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

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal, InvalidOperation
from typing import Mapping, Protocol

from app.services.report_builders import fill_rate
from app.services.source_adapters.canonical import FILL_RATE_CONTRACT, FILL_RATE_OUTPUTS
from app.services.source_adapters.contract import (
    AdapterSpec,
    AdapterUnavailable,
    SourceFacts,
    SourceLimits,
    SourceRequest,
)

PICK_LINES = "vendor_api:pick_lines"
VERSION = "pick_lines.1"
#: the one approved read-only operation
ENDPOINT = "/pick-lines"
LIMITS = SourceLimits(timeout_seconds=20, max_pages=20, max_rows=20_000,
                      max_staleness=timedelta(hours=6))
#: the vendor's statuses this mapping knows; any other refuses the read
STATUSES = frozenset({"PICKED_FULL", "PICKED_SHORT", "PICKED_OVER", "AWAITING"})
FIELDS = ("line_id", "status", "ordered_qty", "picked_qty", "site", "completed_at")


class VendorClient(Protocol):
    """A read-only HTTP client for one vendor, holding its credentials server-side."""

    async def get(self, endpoint: str, params: Mapping[str, str]) -> Mapping:
        """The JSON body of one GET of an approved endpoint."""


@dataclass(frozen=True)
class VendorConnection:
    """The vendor client, account and site code for one tenant's site, from trusted context."""

    client: VendorClient
    account: str
    vendor_site: str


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
    # Step 2: Follow the pages to the end within the limits, otherwise a cut read would be a
    # smaller number.
    lines: dict[str, fill_rate.PickLineFact] = {}
    cursor, as_of, history_from = None, None, None
    for _ in range(LIMITS.max_pages):
        params = {"account": connection.account, "from": request.start.isoformat(),
                  "to": request.end.isoformat(), **({"cursor": cursor} if cursor else {})}
        page = await connection.client.get(ENDPOINT, params)
        as_of, history_from, items, cursor = _page(page)
        for item in items:
            line_id, fact = _normalise(item, connection.vendor_site, request)
            _keep_once(lines, line_id, fact)
        if len(lines) > LIMITS.max_rows:
            raise AdapterUnavailable("partial", f"more than {LIMITS.max_rows} records")
        if cursor is None:
            break
    else:
        raise AdapterUnavailable("partial", f"more than {LIMITS.max_pages} pages")
    # Step 3: Apply the metric's one formula to the canonical lines.
    report = fill_rate.report_from_lines(lines.values(), site_id=request.site,
                                         start=request.start, end=request.end,
                                         source="vendor_api")
    return SourceFacts(record=report.to_record(), is_complete=report.is_complete,
                       fresh_at=as_of, covered_to=as_of,
                       covered_from=datetime.combine(history_from, time.min,
                                                     tzinfo=request.start.tzinfo))


def _page(page: Mapping) -> tuple[datetime, date, list, str | None]:
    """One page's freshness, history start, records and next cursor, or contract_broken."""
    try:
        as_of = _instant(page["as_of"])
        history_from = date.fromisoformat(str(page["history_from"]))
        items, cursor = page["items"], page.get("next_cursor")
    except (KeyError, TypeError, ValueError):
        raise AdapterUnavailable("contract_broken", "a page lacks as_of, history_from or items")
    if not isinstance(items, list) or (cursor is not None and not isinstance(cursor, str)):
        raise AdapterUnavailable("contract_broken", "a page's items or cursor have a wrong type")
    return as_of, history_from, items, cursor


def _normalise(item, vendor_site: str,
               request: SourceRequest) -> tuple[str, fill_rate.PickLineFact]:
    """One vendor record as a canonical pick line, or contract_broken.

    ({line L1, PICKED_SHORT, ordered 10, picked 8, V-BRI, 21 Dec 02:00}) -> ("L1", 10 / 8) ;
    ({status AWAITING, ordered null}) -> expected None (unknown)
    """
    if not isinstance(item, Mapping) or any(name not in item for name in FIELDS):
        raise AdapterUnavailable("contract_broken", "a record lacks a field")
    if item["status"] not in STATUSES:
        raise AdapterUnavailable("contract_broken", f"unknown status {item['status']!r}")
    if item["site"] != vendor_site:
        raise AdapterUnavailable("contract_broken", "a record of another site")
    try:
        at = _instant(item["completed_at"])
    except (TypeError, ValueError):
        raise AdapterUnavailable("contract_broken", "a record time is not a time with a zone")
    if not request.start <= at < request.end:
        raise AdapterUnavailable("contract_broken", "a record outside the window")
    is_unknown = item["status"] == "AWAITING" or item["ordered_qty"] is None
    expected = None if is_unknown else _quantity(item["ordered_qty"])
    return str(item["line_id"]), fill_rate.PickLineFact(expected=expected,
                                                        picked=_quantity(item["picked_qty"]))


def _keep_once(lines: dict, line_id: str, fact: fill_rate.PickLineFact) -> None:
    """Keep one record per line id (the vendor's identity rule); a differing repeat refuses."""
    if lines.setdefault(line_id, fact) != fact:
        raise AdapterUnavailable("contract_broken", f"two versions of record {line_id}")


def _quantity(value) -> Decimal:
    """A non-negative quantity, or contract_broken. (8) -> Decimal('8') ; ("ten") -> refused"""
    try:
        if isinstance(value, bool):
            raise InvalidOperation
        quantity = Decimal(str(value))
    except InvalidOperation:
        raise AdapterUnavailable("contract_broken", "a quantity is not a number") from None
    if not quantity.is_finite() or quantity < 0:
        raise AdapterUnavailable("contract_broken", "a quantity is negative or not finite")
    return quantity


def _instant(value) -> datetime:
    """A time with a zone; a time without one is refused, never guessed."""
    instant = datetime.fromisoformat(str(value))
    if instant.tzinfo is None:
        raise ValueError("no time zone")
    return instant


SPEC = AdapterSpec(name=PICK_LINES, version=VERSION, kinds=("api",), outputs=FILL_RATE_OUTPUTS,
                   contract=FILL_RATE_CONTRACT, limits=LIMITS, fetch=_fetch)
