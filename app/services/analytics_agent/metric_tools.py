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

from app.config.database import async_session
from app.persistence.repositories.customer_repository import get_customer_timezone
from app.services import source_adapters
from app.services.business_dictionary import metrics as dictionary
from app.services.business_dictionary import resolver
from app.services.scoped_data import DataScope
from app.services.teams.sites import list_sites

GET_METRIC = "get_metric"
#: the longest window one call may ask for, so a call stays a bounded read
MAX_WINDOW_DAYS = 92

METRIC_TOOLS = [{
    "name": GET_METRIC,
    "description": (
        "A published business metric (for example fill rate) for one site over a window of whole "
        "days, from the source the business dictionary chooses. Name the metric by its id or its "
        "usual words; never compute it yourself. Returns the figure with its source, versions, "
        "window and evidence, or `unsupported` with the reason."),
    "input_schema": {
        "type": "object",
        "properties": {
            "metric": {"type": "string", "description": "the metric's id or its usual words"},
            "site": {"type": "string", "description": "site id; defaults to the selected site"},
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
        return json.dumps({"unsupported": refused.reason, "detail": detail})
    except source_adapters.AdapterUnavailable as down:
        return json.dumps({"unsupported": "source_unavailable", "detail": str(down)})


async def _serve(scope: DataScope, args: Mapping[str, Any]) -> dict:
    """Resolve, run the chosen adapter, and shape the answer."""
    # Step 1: Read the window as whole days in order and bounded, otherwise one call could ask
    # for years of rows or a window that ends before it starts.
    start, end = _days(args.get("start")), _days(args.get("end"))
    if start is None or end is None or end < start or (end - start).days >= MAX_WINDOW_DAYS:
        raise resolver.Unsupported("bad_window", f"whole days in order, at most {MAX_WINDOW_DAYS}")
    # Step 2: Name the metric by id or words, and the site by the person's choice, defaulting to
    # the one selected; the resolver refuses a site outside their scope.
    metric = await dictionary.find_by_term(str(args.get("metric") or ""))
    key = metric.key if metric else str(args.get("metric") or "")
    allowed = await _allowed_sites(scope)
    site = str(args.get("site") or scope.selected_site or (allowed[0] if len(allowed) == 1 else ""))
    if not site:
        raise resolver.Unsupported("no_site", "name the site; the person sees several")
    picked = await resolver.resolve(key, customer_code=scope.customer_code, site=site,
                                    allowed_sites=allowed, start=start, end=end)
    # Step 3: Run the chosen source over the window in the customer's time zone.
    async with async_session() as db:
        tz = ZoneInfo(await get_customer_timezone(db, scope.customer_code))
    begin = datetime.combine(start, time.min, tzinfo=tz)
    finish = datetime.combine(end + timedelta(days=1), time.min, tzinfo=tz)
    result = await source_adapters.run(picked.adapter, scope.customer_code, site, begin, finish)
    return {
        "metric": {"key": picked.metric.key, "name": picked.metric.name,
                   "version": picked.metric.version, "unit": picked.metric.unit},
        "value": result.record.get(picked.metric.output),
        "site": site,
        "window": {"from": str(start), "to": str(end), "timezone": tz.key},
        "source": {"key": picked.source_key, "mapping_version": picked.mapping_version,
                   "rule": picked.rule},
        "is_complete": result.is_complete,
        "evidence": result.record,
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
