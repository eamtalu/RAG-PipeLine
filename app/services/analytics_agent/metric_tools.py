"""The one reusable metrics tool: a published business metric for a site and window (chunk 413).

The model names the metric (its published id or one of its words), the site and the window; it
never writes a formula and never chooses a source (owner, 22 Dec 2026, Q1 a). Code resolves the
published definition and the source (`business_dictionary.resolver`), runs the source's adapter,
and returns the figure with the source, the mapping and metric versions, the window and the
evidence, so every fact can be audited (C6). Anything that cannot be served is a reason, never a
number: a metric nobody published, a site outside the person's scope, a window no source covers.

Example: "what was fill rate at Brighton yesterday?" -> get_metric(metric="fill rate",
start=yesterday, end=yesterday) -> 0.912 from wms (mapping v1, fill_rate v1), 257 of 303 pick
lines in full.
"""

from __future__ import annotations

import json
from datetime import date, datetime, time, timedelta
from typing import Any, Mapping
from zoneinfo import ZoneInfo

from app.config.database import async_session, reader_session_factory
from app.persistence.repositories.customer_repository import get_customer_timezone
from app.services import scoped_data, source_adapters
from app.services.report_builders import BUILDERS
from app.services.business_dictionary import resolver
from app.services.scoped_data import DataScope
from app.services.teams.sites import list_sites

from app.agent.orchestration.run_plan import METRICS_TOOL  # noqa: E402 - the plan names it

GET_METRIC = METRICS_TOOL
#: the longest window one call may ask for, so a call stays a bounded read
MAX_WINDOW_DAYS = 92

METRIC_TOOLS = [{
    "name": GET_METRIC,
    "description": (
        "A published business metric (for example fill rate) for the site the person has "
        "selected, over a window of whole days, from the source the business dictionary chooses. "
        "Name the metric by its id or its usual words; never compute it yourself. Returns the "
        "figure with its source, versions, window and evidence, or an error with the reason."),
    "input_schema": {
        "type": "object",
        "properties": {
            "metric": {"type": "string", "description": "the metric's id or its usual words"},
            "start": {"type": "string", "description": "first day, YYYY-MM-DD"},
            "end": {"type": "string", "description": "last day, YYYY-MM-DD, inclusive"},
        },
        "required": ["metric", "start", "end"],
    },
}]
METRIC_TOOL_NAMES = frozenset({GET_METRIC})


async def run_metric_tool(scope: DataScope, args: Mapping[str, Any]) -> str:
    """The metric's figure for the scope as JSON, or {"unsupported": reason, "detail": ...}.

    (BRI scope, fill rate, 21 Dec) -> {"value": 0.9, "source": {"key": "wms", ...}, ...} ;
    (LON asked by a BRI person) -> {"unsupported": "not_in_scope", ...}
    """
    try:
        return json.dumps(await _serve(scope, args), default=str)
    except resolver.Unsupported as refused:
        detail = str(refused).split(": ", 1)[1] if ": " in str(refused) else ""
        return _refusal(refused.reason, detail)
    except source_adapters.AdapterUnavailable as down:
        # a source without history and a period not yet started say so; every other reason is
        # "unavailable", with the stable reason in the detail
        reason = {"no_history": "source_no_history",
                  "future_window": "future_window"}.get(down.reason, "source_unavailable")
        return _refusal(reason, str(down))


def _refusal(reason: str, detail: str) -> str:
    """A refusal as an error result, so it never counts as a read or as evidence for a figure.

    ("no_coverage", "...") -> '{"error": "metric not available: no_coverage", "unsupported": ...}'
    """
    return json.dumps({"error": f"metric not available: {reason}", "unsupported": reason,
                       "detail": detail})


async def _serve(scope: DataScope, args: Mapping[str, Any]) -> dict:
    """Resolve, run the chosen adapter, and shape the answer."""
    # Step 1: Read the window as whole days in order and bounded, otherwise one call could ask
    # for years of rows or a window that ends before it starts.
    start, end = _days(args.get("start")), _days(args.get("end"))
    if start is None or end is None or end < start or (end - start).days >= MAX_WINDOW_DAYS:
        raise resolver.Unsupported("bad_window", f"whole days in order, at most {MAX_WINDOW_DAYS}")
    # Step 2: Refuse a closed scope before anything is read, and take the site from the trusted
    # context only: the selected site, or the person's one site. A model never narrows "All
    # sites" to a site of its choosing (review of step M).
    if scope.is_closed:
        raise resolver.Unsupported("closed_scope", scope.closed_reason)
    # the pick figures are operations data: a scope without it is refused before any read, so an
    # empty read can never become a grounded zero (third review of step M)
    if scope.category_is_closed("operations"):
        raise resolver.Unsupported("category_closed", "operations data is not in this scope")
    if scope.all_sites or not (scope.selected_site or len(scope.site_ids) == 1):
        # All sites, even with one active site: the metric is served per selected site, and the
        # scope of All sites names no warehouse pairs to read (second review of step M)
        raise resolver.Unsupported("all_sites_not_supported",
                                   "this metric is served for one selected site")
    allowed = await _allowed_sites(scope)
    site = scope.selected_site or scope.site_ids[0]
    if args.get("site") and str(args["site"]) != site:
        raise resolver.Unsupported("site_mismatch", f"the selected site is {site}")
    # Step 3: Resolve the metric by id or words and its source, in one snapshot.
    picked = await resolver.resolve(str(args.get("metric") or ""),
                                    customer_code=scope.customer_code, site=site,
                                    allowed_sites=allowed, start=start, end=end)
    # Step 4: Run the chosen source over the window in the customer's time zone, reading only the
    # scope's (company, warehouse) pairs.
    async with async_session() as db:
        tz = ZoneInfo(await get_customer_timezone(db, scope.customer_code))
    begin = datetime.combine(start, time.min, tzinfo=tz)
    finish = datetime.combine(end + timedelta(days=1), time.min, tzinfo=tz)
    places = tuple((p.company, p.warehouse) for p in scope.site_places)
    if not places:
        raise resolver.Unsupported("no_site", "the scope names no warehouse to read")

    def scoped_reader():
        # the person's scoped reader: categories, company, sites and the database's row rules
        return scoped_data.open_session(reader_session_factory(async_session), scope)

    result = await source_adapters.run(picked.adapter, scope.customer_code, site, places, begin,
                                       finish, session_factory=scoped_reader)
    return {
        "metric": {"key": picked.metric.key, "name": picked.metric.name,
                   "version": picked.metric.version, "unit": picked.metric.unit},
        "value": result.record.get(picked.metric.output),
        "site": site,
        "window": {"from": str(start), "to": str(end), "timezone": tz.key},
        # the facts record every version they rest on (C6): the metric's above, the mapping's,
        # and the adapter's that read the source, with the data's freshness (chunk 414)
        "source": {"key": picked.source_key, "mapping_version": picked.mapping_version,
                   "rule": picked.rule, "adapter": result.adapter,
                   "adapter_version": result.adapter_version,
                   "fresh_at": result.fresh_at.isoformat() if result.fresh_at else None,
                   "read_at": result.read_at.isoformat() if result.read_at else None},
        "is_complete": result.is_complete,
        # the supporting counts only: another metric's figure needs its own resolution (fifth
        # review of step M), so the builder's other outputs are left out
        "evidence": {k: v for k, v in result.record.items()
                     if k not in BUILDERS.get(picked.metric.builder, ())
                     or k == picked.metric.output},
    }


async def _allowed_sites(scope: DataScope) -> tuple[str, ...]:
    """The sites the person may see: their own, or every active site when they hold all."""
    if not scope.all_sites:
        return tuple(scope.site_ids)
    async with async_session() as db:
        return tuple(site.site_id for site in await list_sites(db, scope.customer_code))


def _days(value: Any) -> date | None:
    """A YYYY-MM-DD day, or None. ("2026-12-21") -> date(2026, 12, 21) ; ("soon") -> None"""
    try:
        return date.fromisoformat(str(value))
    except ValueError:
        return None
