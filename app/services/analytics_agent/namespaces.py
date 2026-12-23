"""The `logs` and `analytics` namespaces: today's analytics tools, registered unchanged.

Outside app/agent because the tools read Postgres through app.persistence; the channel that
composes the registry calls these builders. Each runner opens a session per call, never per run,
so no pooled connection is held while the model thinks (step 3).
"""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from dataclasses import replace
from typing import Any, AsyncIterator, Mapping

from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.capabilities.spec import Namespace, ToolSpec
from app.agent.contracts import AgentRequest, ExecutionContext
from app.agent.runtime.trace import note_call
from app.config.database import SessionFactory, async_session, reader_session_factory
from app.services.analytics_agent import (
    activity_tools,
    metric_tools,
    story_tools,
    action_tools, advisory_tools, at_risk_tools, forecast_tools, presentation_tools, usage_tools,
)
from app.services import scoped_data
from app.services.ask import actions as action_registry
from app.services.analytics_agent.tools import RECIPES, RELEASE_TOOLS, run_release_tool
from app.services.log_agent import tools as log_tools

#: How often one drawing tool may be called while one answer is drafted.
DRAWING_CALLS_PER_ANSWER = 2
#: The drawing tools that redraw a data result as a picture, refused when the page already draws
#: one (chunk 259); key figures, findings and follow-ups are not pictures of the grid.
REDRAWS_A_PICTURE = frozenset({presentation_tools.SHOW_TABLE, presentation_tools.SHOW_CHART,
                               presentation_tools.CHART_FROM_DATA})

#: The schemas and recipes as text, exactly as the analytics agent has always been given them:
#: a figure that appears here was given to the model, not invented. The log tools are not in it.
ANALYTICS_TOOL_TEXT = json.dumps(
    [RELEASE_TOOLS, RECIPES, at_risk_tools.AT_RISK_TOOLS, at_risk_tools.RECIPES,
     forecast_tools.FORECAST_TOOLS, forecast_tools.RECIPES, activity_tools.ACTIVITY_TOOLS, activity_tools.RECIPES,
     story_tools.STORY_TOOLS, story_tools.RECIPES],
    default=str
)
_AT_RISK_NAMES = frozenset(spec["name"] for spec in at_risk_tools.AT_RISK_TOOLS)


def _scope(context: ExecutionContext, request: AgentRequest) -> scoped_data.DataScope:
    """The data this run may read: the asker's own scope, or every site for a system caller.

    (a Teams question from a BRI supervisor) -> BRI scope ; (the web's service caller) -> all sites
    """
    return scoped_data.scope_of(request.data_scope, customer_code=context.tenant,
                                is_service=request.principal.kind == "service")


def _space(context: ExecutionContext, request: AgentRequest) -> str:
    """The data space a run's tools read: the one its scope names (chunk 405).

    In Test view the scope is the linked test space while the request still belongs to the live
    customer, for quotas, usage and traces; the tools must read where the scope reads, otherwise
    a table limited to the scope's space is asked for the live space's rows and returns nothing.
    (a live question) -> "acme" ; (the same person in Test view) -> "acme-test"
    """
    return _scope(context, request).customer_code


@asynccontextmanager
async def _scoped(session_factory: SessionFactory, context: ExecutionContext,
                  request: AgentRequest) -> AsyncIterator[AsyncSession]:
    """A session limited to what this run may read; on the way out the call's trace entry is told
    which tables it read and which of them are closed to the asker.

    (a BRI supervisor's call that read advisories) -> note tables=["advisories"], closed=[]
    """
    scope = _scope(context, request)
    # The reader user's sessions when the database lock is on (step 1b), else the one given.
    async with scoped_data.open_session(reader_session_factory(session_factory), scope) as db:
        try:
            yield db
        finally:
            tables = scoped_data.tables_read(db)
            note_call(tables=sorted(tables), closed=scoped_data.closed_tables(tables, scope))


def logs_namespace(session_factory: SessionFactory = async_session) -> Namespace:
    """The eight read-only log tools (transactions, entries, metrics), with no extra text.

    () -> Namespace("logs", 8 specs, runner on the app pool)
    """

    async def run(
        context: ExecutionContext, request: AgentRequest, name: str, args: Mapping[str, Any]
    ) -> str:
        async with _scoped(session_factory, context, request) as db:
            return await log_tools.execute_tool(name, dict(args), db, _space(context, request))

    return Namespace(
        name="logs", specs=tuple(ToolSpec.from_dict("logs", s) for s in log_tools.TOOLS), runner=run
    )


def analytics_namespace(session_factory: SessionFactory = async_session) -> Namespace:
    """The four release tools, the five at-risk tools, the two advisory tools, the forecast tool,
    the usage tool (step 18), the activity tool (step 20) and the story tool (step 21), with their
    schemas and recipes as text.

    () -> Namespace("analytics", 15 specs, runner on the app pool, tool_text=ANALYTICS_TOOL_TEXT)
    """

    async def run(
        context: ExecutionContext, request: AgentRequest, name: str, args: Mapping[str, Any]
    ) -> str:
        # the data space the scope reads: the live one, or the test space in Test view
        space = _space(context, request)
        async with _scoped(session_factory, context, request) as db:
            if name in _AT_RISK_NAMES:
                return await at_risk_tools.run_at_risk_tool(name, dict(args), db, space)
            if name in advisory_tools.ADVISORY_TOOL_NAMES:
                return await advisory_tools.run_advisory_tool(db, space, name, args)
            if name in forecast_tools.FORECAST_TOOL_NAMES:
                return await forecast_tools.run_forecast_tool(db, space, name, args)
            if name in usage_tools.USAGE_TOOL_NAMES:
                # the usage figures name people, so the asker's own record decides
                # and a look at names is audited in a session of its own, because this one
                # may belong to the read-only database user and is never committed
                return await usage_tools.run_usage_tool(
                    db, context.tenant, request.principal.object_id, name, args,
                    audit_session=session_factory,
                    # the person's own words, never the text with the backend's notes added
                    asked_text=request.asked_text)
            if name in activity_tools.ACTIVITY_TOOL_NAMES:
                return await activity_tools.run_activity_tool(db, space, name, args)
            if name in story_tools.STORY_TOOL_NAMES:
                return await story_tools.run_story_tool(db, space, name, args)
            if name in metric_tools.METRIC_TOOL_NAMES:
                # the governed metrics tools (chunks 413, 415): the scope is checked before any
                # read, and each result names its published definition
                return await metric_tools.run(name, _scope(context, request), args)
            return await run_release_tool(name, dict(args), db, space)

    specs = tuple(
        ToolSpec.from_dict("analytics", s)
        for s in (*RELEASE_TOOLS, *at_risk_tools.AT_RISK_TOOLS, *advisory_tools.ADVISORY_TOOLS,
                  *forecast_tools.FORECAST_TOOLS, *usage_tools.USAGE_TOOLS, *activity_tools.ACTIVITY_TOOLS,
                  *story_tools.STORY_TOOLS, *metric_tools.METRIC_TOOLS)
    )
    async def authorize(
        context: ExecutionContext, request: AgentRequest, name: str, args: Mapping[str, Any]
    ) -> str | None:
        # the executor's own scope check before any governed read (Gate 2 step J)
        return metric_tools.authorize(_scope(context, request), args)

    return Namespace(name="analytics", specs=specs, runner=run, tool_text=ANALYTICS_TOOL_TEXT,
                     authorize=authorize)


def presentation_namespace(enabled: bool) -> Namespace:
    """The three presentation tools (chart, table, follow-ups), or an empty namespace while the
    `ANALYTICS_AGENT_PRESENTATION` switch is off, so the profile may always list it.

    (True) -> Namespace("presentation", 6 specs) ; (False) -> Namespace("presentation", no specs)
    """

    async def run(
        context: ExecutionContext, request: AgentRequest, name: str, args: Mapping[str, Any]
    ) -> str:
        return await presentation_tools.run_presentation_tool(name, args)

    # a drawing tool is useful twice per answer at most (a first try and one correction); past
    # that the executor stops a model that keeps redrawing (chunk 256)
    # a table or a chart of a grid the page draws as a heat map gets no try at all (chunk 259)
    specs = (
        tuple(replace(ToolSpec.from_dict("presentation", s), max_calls_per_run=DRAWING_CALLS_PER_ANSWER,
                      refused_when_already_drawn=s["name"] in REDRAWS_A_PICTURE)
              for s in presentation_tools.PRESENTATION_TOOLS)
        if enabled
        else ()
    )
    return Namespace(name="presentation", specs=specs, runner=run)


def actions_namespace(enabled: bool, session_factory: SessionFactory = async_session) -> Namespace:
    """The action tools (step 8 and step 18: one propose tool per real action and one demo tool,
    from the registry; step 14c: watch_now and stop_watching), or an empty namespace while the
    presentation switch is off, so the profile may always list it. The runner reads the asker's
    own record.

    (True) -> Namespace("actions", 9 specs) ; (False) -> Namespace("actions", no specs)
    """

    async def run(
        context: ExecutionContext, request: AgentRequest, name: str, args: Mapping[str, Any]
    ) -> str:
        async with session_factory() as db:
            return await action_tools.run_action_tool(
                db, context.tenant, request.principal.object_id, request.site_id, name, args,
                actor_name=getattr(request.principal, "display_name", None))

    # each action tool names the permission its action needs, so that a person who lacks it is
    # never shown the tool (chunk 384); the watch tools need none beyond asking
    needs = {
        (action.tool_name if action.mode == action_registry.REAL else action_registry.DEMO_TOOL):
            action.capability
        for action in action_registry.ACTIONS
    }
    specs = (
        # the watch tools belong to no listed action; like every Ask action they need "ask"
        # every action tool proposes or makes a change, so a run that called one is never
        # started again (chunk 398)
        tuple(replace(ToolSpec.from_dict("actions", s), needs=needs.get(s["name"], "ask"),
                      cost_class="write")
              for s in action_tools.ACTION_TOOLS)
        if enabled else ()
    )
    return Namespace(name="actions", specs=specs, runner=run)
