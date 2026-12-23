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
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Any, Callable, Mapping
from zoneinfo import ZoneInfo

from app.config.database import async_session, reader_session_factory
from app.persistence.repositories.customer_repository import get_customer_timezone
from app.services import scoped_data, source_adapters
from app.services.report_builders import BUILDERS, BY_SITE_ALONE
from app.services.business_dictionary import resolver
from app.services.scoped_data import DataScope
from app.services.teams.sites import list_sites

from app.agent.orchestration.run_plan import METRICS_TOOL  # noqa: E402 - the plan names it

GET_METRIC = METRICS_TOOL
#: the longest window one call may ask for, so a call stays a bounded read
MAX_WINDOW_DAYS = 92

LIST_METRIC_ROWS = "list_metric_rows"
#: the most supporting rows one call returns; the total still counts every one
MAX_ROWS = 200
_WINDOW = {
    "metric": {"type": "string", "description": "the metric's id or its usual words"},
    "start": {"type": "string", "description": "first day, YYYY-MM-DD"},
    "end": {"type": "string", "description": "last day, YYYY-MM-DD, inclusive"},
}

METRIC_TOOLS = [{
    "name": GET_METRIC,
    "description": (
        "A published business metric (for example fill rate) for the site the person has "
        "selected, over a window of whole days, from the source the business dictionary chooses. "
        "Name the metric by its id or its usual words; never compute it yourself. Returns the "
        "figure with its definition, provenance, window and evidence, or an error with the "
        "reason."),
    "input_schema": {"type": "object", "properties": dict(_WINDOW),
                     "required": ["metric", "start", "end"]},
    # a governed tool: it resolves a published definition from its input (Gate 2 step J)
    "governed_definition": "resolved",
}, {
    "name": LIST_METRIC_ROWS,
    "description": (
        "The rows behind a published metric's figure (for example the short pick lines behind "
        "the short-line count), for the selected site and window, read with the figure from one "
        "snapshot of the same source, so the list reconciles to the count. Returns the rows, "
        "their total and the same definition and provenance as get_metric."),
    "input_schema": {"type": "object", "properties": {
        **_WINDOW,
        "limit": {"type": "integer", "description": f"rows to return, at most {MAX_ROWS}"}},
        "required": ["metric", "start", "end"]},
    "governed_definition": "resolved",
}]
METRIC_TOOL_NAMES = frozenset({GET_METRIC, LIST_METRIC_ROWS})


@dataclass(frozen=True)
class _Prepared:
    """A request checked and resolved, before any source read."""

    picked: resolver.Resolution
    site: str
    start: date
    end: date
    tz: ZoneInfo
    places: tuple[tuple[str | None, str], ...]
    reader: Callable


async def run(tool: str, scope: DataScope, args: Mapping[str, Any]) -> str:
    """One governed metrics tool's result as JSON, or {"unsupported": reason, "detail": ...}.

    (get_metric, BRI scope, fill rate, 21 Dec) -> {"value": 0.9, "definition": {...}, ...} ;
    (list_metric_rows, short lines) -> {"rows": [...], "total": 1, ...} ; (LON asked by a BRI
    person) -> {"unsupported": "not_in_scope", ...}
    """
    try:
        prepared = await _prepare(scope, args)
        if tool == LIST_METRIC_ROWS:
            return json.dumps(await _serve_rows(scope, prepared, args.get("limit")), default=str)
        return json.dumps(await _serve_metric(scope, prepared), default=str)
    except resolver.Unsupported as refused:
        detail = str(refused).split(": ", 1)[1] if ": " in str(refused) else ""
        return _refusal(refused.reason, detail)
    except source_adapters.AdapterUnavailable as down:
        # a source without history and a period not yet started say so; every other reason is
        # "unavailable", with the stable reason in the detail
        reason = {"no_history": "source_no_history",
                  "future_window": "future_window"}.get(down.reason, "source_unavailable")
        return _refusal(reason, str(down))


async def run_metric_tool(scope: DataScope, args: Mapping[str, Any]) -> str:
    """The metric's figure for the scope as JSON, or a refusal (`run` of get_metric)."""
    return await run(GET_METRIC, scope, args)


def _refusal(reason: str, detail: str) -> str:
    """A refusal as an error result, so it never counts as a read or as evidence for a figure.

    ("no_coverage", "...") -> '{"error": "metric not available: no_coverage", "unsupported": ...}'
    """
    return json.dumps({"error": f"metric not available: {reason}", "unsupported": reason,
                       "detail": detail})


def authorize(scope: DataScope, args: Mapping[str, Any]) -> dict | None:
    """The executor's scope check of a governed metrics call (Gate 2 step J): None to allow,
    else the refusal's fields with their stable reason, before the tool's code runs.

    (Brighton selected, no site argument) -> None ; (All sites) -> {"unsupported":
    "all_sites_not_supported", ...} ; (site "LON" asked in a Brighton scope) -> site_mismatch
    """
    refused = _scope_refusal(scope, args)
    return None if refused is None else json.loads(_refusal(*refused))


def _scope_refusal(scope: DataScope, args: Mapping[str, Any]) -> tuple[str, str] | None:
    """Why the scope cannot be read for this call, as (reason, detail), or None. The site comes
    from the trusted context: the selected site, or the person's one site; a model never
    narrows "All sites" to a site of its choosing (review of step M)."""
    if scope.is_closed:
        return "closed_scope", scope.closed_reason
    # the pick figures are operations data: a scope without it is refused before any read, so an
    # empty read can never become a grounded zero (third review of step M)
    if scope.category_is_closed("operations"):
        return "category_closed", "operations data is not in this scope"
    if scope.all_sites or not (scope.selected_site or len(scope.site_ids) == 1):
        # All sites, even with one active site: the metric is served per selected site, and the
        # scope of All sites names no warehouse pairs to read (second review of step M)
        return "all_sites_not_supported", "this metric is served for one selected site"
    # a selected site must be one of the person's, and the scope cut down to it: otherwise the
    # warehouse pairs of every held site would be read under the selected site's label
    # (second review of step J part 1)
    if scope.selected_site and scope.selected_site not in scope.site_ids:
        return "not_in_scope", f"{scope.selected_site} is not one of your sites"
    if scope.selected_site and tuple(scope.site_ids) != (scope.selected_site,):
        return "scope_not_narrowed", "the scope was not cut down to the selected site"
    site = scope.selected_site or scope.site_ids[0]
    if args.get("site") and str(args["site"]) != site:
        return "site_mismatch", f"the selected site is {site}"
    # a site with pairs only under another company still names a warehouse: a figure read by
    # site alone may read it, any other is refused once its definition is known (`_prepare`)
    if not (scope.site_places or scope.places or scope.site_ids):
        return "no_site", "the scope names no warehouse to read"
    return None


async def _prepare(scope: DataScope, args: Mapping[str, Any]) -> _Prepared:
    """Check the window and the scope, and resolve the definition and its source, all before
    any source read (acceptance test 38: a published definition grants no access)."""
    # Step 1: Read the window as whole days in order and bounded, otherwise one call could ask
    # for years of rows or a window that ends before it starts.
    start, end = _days(args.get("start")), _days(args.get("end"))
    if start is None or end is None or end < start or (end - start).days >= MAX_WINDOW_DAYS:
        raise resolver.Unsupported("bad_window", f"whole days in order, at most {MAX_WINDOW_DAYS}")
    # Step 2: Check the scope before anything is read (the executor has run the same check,
    # `authorize`), and take the site from the trusted context only.
    refused = _scope_refusal(scope, args)
    if refused is not None:
        raise resolver.Unsupported(*refused)
    allowed = await _allowed_sites(scope)
    site = scope.selected_site or scope.site_ids[0]
    # Step 3: Resolve the metric by id or words and its source, in one snapshot.
    picked = await resolver.resolve(str(args.get("metric") or ""),
                                    customer_code=scope.customer_code, site=site,
                                    allowed_sites=allowed, start=start, end=end)
    # a definition written for another formula (an earlier fill rate) is refused, never served
    # this build's number under its version (review of chunk 419)
    if not source_adapters.supplies(picked.adapter, picked.metric.output, picked.metric.builder):
        raise resolver.Unsupported(
            "definition_mismatch", f"{picked.metric.key} v{picked.metric.version} names the "
            f"formula {picked.metric.builder!r}, which its source does not compute")
    # Step 4: Take the scope's (company, warehouse) pairs, so the source reads only those; a
    # figure of the company's data needs at least one pair of the company, one read by site
    # alone does not (review of chunk 423)
    if not scope.site_places and picked.metric.builder not in BY_SITE_ALONE:
        raise resolver.Unsupported("no_site", "the scope names no warehouse to read")
    places = tuple((p.company, p.warehouse) for p in scope.site_places)
    async with async_session() as db:
        tz = ZoneInfo(await get_customer_timezone(db, scope.customer_code))

    def scoped_reader():
        # the person's scoped reader: categories, company, sites and the database's row rules
        return scoped_data.open_session(reader_session_factory(async_session), scope)

    return _Prepared(picked=picked, site=site, start=start, end=end, tz=tz, places=places,
                     reader=scoped_reader)


def _bounds(prepared: _Prepared) -> tuple[datetime, datetime]:
    """The window as instants in the customer's time zone: [first day 00:00, last day + 1)."""
    begin = datetime.combine(prepared.start, time.min, tzinfo=prepared.tz)
    return begin, datetime.combine(prepared.end + timedelta(days=1), time.min,
                                   tzinfo=prepared.tz)


def _declared(prepared: _Prepared, result) -> dict:
    """What every governed result names: the definition, the window and the provenance (C6)."""
    picked = prepared.picked
    provenance = {"source": picked.source_key, "mapping_version": picked.mapping_version,
                  "rule": picked.rule, "adapter": result.adapter,
                  "adapter_version": result.adapter_version,
                  "fresh_at": result.fresh_at.isoformat() if result.fresh_at else None,
                  "read_at": result.read_at.isoformat() if result.read_at else None}
    return {
        "definition": {"key": picked.metric.key, "version": picked.metric.version},
        "metric": {"key": picked.metric.key, "name": picked.metric.name,
                   "version": picked.metric.version, "unit": picked.metric.unit},
        "grain": picked.metric.grain,
        "site": prepared.site,
        "window": {"from": str(prepared.start), "to": str(prepared.end),
                   "timezone": prepared.tz.key},
        "provenance": provenance,
        # kept under its step M name for the governed answer and older readers
        "source": {"key": picked.source_key, **{k: v for k, v in provenance.items()
                                                 if k != "source"}},
    }


async def _serve_metric(scope: DataScope, prepared: _Prepared) -> dict:
    """The figure of the resolved metric from its chosen source."""
    begin, finish = _bounds(prepared)
    result = await source_adapters.run(prepared.picked.adapter, scope.customer_code,
                                       prepared.site, prepared.places, begin, finish,
                                       session_factory=prepared.reader)
    output = prepared.picked.metric.output
    return {
        **_declared(prepared, result),
        "value": result.record.get(output),
        "is_complete": result.is_complete,
        # the supporting counts only: another metric's figure needs its own resolution (fifth
        # review of step M), so the builder's other outputs are left out
        "evidence": {k: v for k, v in result.record.items()
                     if k not in BUILDERS.get(prepared.picked.metric.builder, ())
                     or k == output},
    }


async def _serve_rows(scope: DataScope, prepared: _Prepared, limit) -> dict:
    """The rows behind the resolved metric's figure, read with it from one snapshot."""
    begin, finish = _bounds(prepared)
    limit = max(1, min(int(limit or 50), MAX_ROWS))
    output = prepared.picked.metric.output
    result = await source_adapters.run_rows(prepared.picked.adapter, output, limit,
                                            scope.customer_code, prepared.site,
                                            prepared.places, begin, finish,
                                            session_factory=prepared.reader)
    return {
        **_declared(prepared, result),
        "value": result.record.get(output),
        "rows": list(result.rows),
        "total": result.total,
        # the source's own completeness (lines with no expected quantity), kept apart from
        # whether this list shows every row (review of step J part 1)
        "is_complete": result.is_complete,
        "is_list_complete": result.total is not None and len(result.rows) >= result.total,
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
