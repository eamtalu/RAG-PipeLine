"""The weekly review's governed reader: one published metric through the executor's path.

The Stock worker never calls a source itself. Each read runs the executor's scope check
(`metric_tools.authorize`), then the governed metrics tool, then the executor's result check
(`checked_governed_result`), exactly as an Ask tool call does, under the run's frozen scope.
Every read names the week being run, and a scope of another tenant or site than that week's
is refused before anything is read (reviews of step J part 2).
"""

from __future__ import annotations

import errno
import json
import socket
from typing import Any, Mapping

from sqlalchemy import exc as sqlalchemy_exc

from app.agent.capabilities.governed import RESOLVED, checked_governed_result
from app.agent.workflows.weekly_review import Week
from app.services.analytics_agent import metric_tools
from app.services.scoped_data import DataScope


#: PostgreSQL's "query canceled", the SQLSTATE of a statement timeout
STATEMENT_TIMEOUT = "57014"
#: the SQLSTATE class of a lost or refused connection
CONNECTION_CLASS = "08"
#: the socket failures of a database connection, by errno; any other OSError is not one
SOCKET_FAILURES = {
    errno.ENETUNREACH: "upstream_failed", errno.EHOSTUNREACH: "upstream_failed",
    errno.ENETDOWN: "upstream_failed", errno.EHOSTDOWN: "upstream_failed",
    errno.ECONNREFUSED: "upstream_failed", errno.ECONNRESET: "upstream_failed",
    errno.ECONNABORTED: "upstream_failed", errno.ETIMEDOUT: "timed_out",
}


def database_failure_kind(failed: BaseException) -> str | None:
    """How a failure on the way to a figure is that metric's refusal, or None when it is not
    one (a bug, or a cancellation, which must escape) (ninth to eleventh reviews of step J).

    (TimeoutError) -> "timed_out" ; (ConnectionRefusedError) -> "upstream_failed" ;
    (KeyError) -> None
    """
    if isinstance(failed, (TimeoutError, sqlalchemy_exc.TimeoutError)):
        return "timed_out"
    # a refused or lost connection, or a database host name that could not be resolved for
    # now (socket.gaierror, twelfth review); not every OSError, which could be a bug
    if isinstance(failed, (ConnectionError, socket.gaierror, sqlalchemy_exc.InterfaceError)):
        return "upstream_failed"
    # a socket that could not reach the database, known by its errno (thirteenth review)
    if isinstance(failed, OSError) and failed.errno in SOCKET_FAILURES:
        return SOCKET_FAILURES[failed.errno]
    if isinstance(failed, sqlalchemy_exc.DBAPIError):
        state = _sqlstate(failed) or ""
        if state == STATEMENT_TIMEOUT:
            return "timed_out"
        if state.startswith(CONNECTION_CLASS) or failed.connection_invalidated:
            return "upstream_failed"
        if isinstance(failed, sqlalchemy_exc.OperationalError):
            return "upstream_failed"
    return None


def _sqlstate(failed: Exception) -> str | None:
    """The SQLSTATE the driver gave, if any. (a wrapped statement timeout) -> "57014" """
    orig = getattr(failed, "orig", None)
    return getattr(orig, "sqlstate", None) or getattr(orig, "pgcode", None)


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
        except Exception as failed:  # noqa: BLE001 - classified below; others re-raised
            kind = database_failure_kind(failed)
            if kind is None:
                raise
            return {"error": "metric not available: source_unavailable",
                    "unsupported": "source_unavailable",
                    "detail": f"{kind}: {type(failed).__name__}"}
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
