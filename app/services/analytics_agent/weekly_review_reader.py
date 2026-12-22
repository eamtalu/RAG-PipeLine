"""The weekly review's governed reader: one published metric through the executor's path.

The Stock worker never calls a source itself. Each read runs the executor's scope check
(`metric_tools.authorize`), then the governed metrics tool, then the executor's result check
(`checked_governed_result`), exactly as an Ask tool call does, under the run's frozen scope.
The reader is bound to its week: a scope of another tenant or site, or days other than the
week's, is refused before anything is read (review of step J part 2).
"""

from __future__ import annotations

import json
from typing import Any, Mapping

from app.agent.capabilities.governed import RESOLVED, checked_governed_result
from app.agent.workflows.weekly_review import Week
from app.services.analytics_agent import metric_tools
from app.services.scoped_data import DataScope


class ScopedMetricReader:
    """Reads published metrics for one frozen scope, for one week of the run."""

    def __init__(self, scope: DataScope, week: Week):
        self._scope = scope
        self._week = week

    async def read(self, metric: str, start: str, end: str) -> Mapping[str, Any]:
        """The governed result or refusal. (fill_rate, the week's days) -> {"value": 0.9,
        "definition": {...}, ...} ; (a scope of London for a Brighton week) -> scope_mismatch"""
        # Step 1: Hold the scope and the days to the run's week, so a reader made for one
        # tenant or site can never read another under the week's label.
        mismatch = self._mismatch(start, end)
        if mismatch is not None:
            return {"error": "metric not available: scope_mismatch",
                    "unsupported": "scope_mismatch", "detail": mismatch}
        # Step 2: The executor's scope check before any read, as for an Ask tool call.
        args = {"metric": metric, "start": start, "end": end}
        refusal = metric_tools.authorize(self._scope, args)
        if refusal is not None:
            return refusal
        # Step 3: The governed tool, then the executor's check of its declared definition.
        result = await metric_tools.run(metric_tools.GET_METRIC, self._scope, args)
        return json.loads(checked_governed_result(RESOLVED, metric_tools.GET_METRIC, result))

    def _mismatch(self, start: str, end: str) -> str | None:
        """Why the scope or the days are not the week's, or None."""
        scope, week = self._scope, self._week
        site = scope.selected_site or (scope.site_ids[0] if len(scope.site_ids) == 1 else None)
        if scope.customer_code != week.customer_code:
            return "the scope belongs to another tenant than the week"
        if site != week.site:
            return f"the scope's site is not the week's ({week.site})"
        if (start, end) != (week.start, week.end):
            return "the days asked are not the week's"
        return None
