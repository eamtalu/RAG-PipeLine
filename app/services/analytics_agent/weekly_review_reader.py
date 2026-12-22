"""The weekly review's governed reader: one published metric through the executor's path.

The Stock worker never calls a source itself. Each read runs the executor's scope check
(`metric_tools.authorize`), then the governed metrics tool, then the executor's result check
(`checked_governed_result`), exactly as an Ask tool call does, under the run's frozen scope.
Every read names the week being run, and a scope of another tenant or site than that week's
is refused before anything is read (reviews of step J part 2).
"""

from __future__ import annotations

import json
from typing import Any, Mapping

from sqlalchemy import exc as sqlalchemy_exc

from app.agent.capabilities.governed import RESOLVED, checked_governed_result
from app.agent.workflows.weekly_review import Week
from app.services.analytics_agent import metric_tools
from app.services.scoped_data import DataScope


#: the database failures that are a metric's refusal, never the whole step's error
DATABASE_FAILURES = (TimeoutError, sqlalchemy_exc.TimeoutError, sqlalchemy_exc.OperationalError,
                     sqlalchemy_exc.InterfaceError)


#: PostgreSQL's "query canceled", the SQLSTATE of a statement timeout
STATEMENT_TIMEOUT = "57014"


def _sqlstate(failed: Exception) -> str | None:
    """The SQLSTATE the driver gave, if any. (a wrapped statement timeout) -> "57014" """
    orig = getattr(failed, "orig", None)
    return getattr(orig, "sqlstate", None) or getattr(orig, "pgcode", None)


def _refusal_of(failed: Exception) -> dict:
    """A database failure as the metric's refusal, with its stable reason and no message.

    (a pool or statement timeout) -> timed_out ; (a lost connection) -> upstream_failed
    """
    is_timeout = isinstance(failed, (TimeoutError, sqlalchemy_exc.TimeoutError)) or (
        "timeout" in type(getattr(failed, "orig", None)).__name__.lower()
        or "cancel" in type(getattr(failed, "orig", None)).__name__.lower())
    kind = "timed_out" if is_timeout else "upstream_failed"
    return {"error": "metric not available: source_unavailable",
            "unsupported": "source_unavailable", "detail": f"{kind}: {type(failed).__name__}"}


class ScopedMetricReader:
    """Reads published metrics for one frozen scope."""

    def __init__(self, scope: DataScope):
        self._scope = scope

    async def read(self, week: Week, metric: str) -> Mapping[str, Any]:
        """The governed result or refusal for this very week. (Brighton week, fill_rate) ->
        {"value": 0.9, "definition": {...}, ...} ; (a London scope, or another tenant) ->
        scope_mismatch"""
        # Step 1: Hold the scope to the week being run, so a reader made for one tenant or site
        # can never read another under the week's label.
        mismatch = self._mismatch(week)
        if mismatch is not None:
            return {"error": "metric not available: scope_mismatch",
                    "unsupported": "scope_mismatch", "detail": mismatch}
        # Step 2: The executor's scope check before any read, as for an Ask tool call.
        args = {"metric": metric, "start": week.start, "end": week.end}
        refusal = metric_tools.authorize(self._scope, args)
        if refusal is not None:
            return refusal
        # Step 3: The governed tool, then the executor's check of its declared definition. A
        # known database timeout or lost connection on the way (the dictionary lookup included)
        # is this metric's refusal, so the step keeps what it read and retries only this read;
        # a cancellation or an unexpected error still escapes (ninth review of step J part 2).
        try:
            result = await metric_tools.run(metric_tools.GET_METRIC, self._scope, args)
        except DATABASE_FAILURES as failed:
            return _refusal_of(failed)
        except sqlalchemy_exc.DBAPIError as failed:
            # a statement timeout reaches us as the driver's generic error with SQLSTATE 57014
            # (tenth review); any other database error is a bug and escapes
            if _sqlstate(failed) != STATEMENT_TIMEOUT:
                raise
            return _refusal_of(TimeoutError("statement timeout"))
        return json.loads(checked_governed_result(RESOLVED, metric_tools.GET_METRIC, result))

    def _mismatch(self, week: Week) -> str | None:
        """Why the scope is not the week's, or None."""
        scope = self._scope
        site = scope.selected_site or (scope.site_ids[0] if len(scope.site_ids) == 1 else None)
        if scope.customer_code != week.customer_code:
            return "the scope belongs to another tenant than the week"
        if site != week.site:
            return f"the scope's site is not the week's ({week.site})"
        return None
