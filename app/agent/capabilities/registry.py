"""The registry: every spec under its namespace, and the offered set built per run."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any, Iterable, Mapping, Sequence

from app.agent.capabilities.governed import bare_refusal, checked_governed_result
from app.agent.capabilities.arguments import checked_arguments
from app.agent.capabilities.spec import Namespace, ToolSet, ToolSpec
from app.agent.contracts import AgentRequest, ExecutionContext, ToolPlan
from app.agent.runtime.guards import wrap_tool
from app.agent.runtime.trace import RunTrace, collecting_call_notes

logger = logging.getLogger(__name__)


class ToolLoopStopped(Exception):
    """A drawing tool was called again after it had already been told to stop; the run loop
    catches this and ends the draft with what was drawn (chunk 256)."""

    def __init__(self, tool: str):
        super().__init__(f"{tool} was called again after its limit")
        self.tool = tool


#: The key a data result carries when the page draws its picture by itself, such as the heat map
#: of an activity grid (`wms_activity`'s drawn_for_you, chunk 257). A tool spec marked
#: refused_when_already_drawn is not run after such a result (chunk 259).
ALREADY_DRAWN_MARKER = '"drawn_for_you"'
#: Where the executor remembers, among the call counts, that the last data result was drawn.
_DRAWN = "__already_drawn__"


def already_drawn_reply(name: str) -> str:
    """What a table or chart call is answered with after a result whose picture the page draws:
    a refusal in the words a refused drawing call uses, with no figure.

    >>> "already drawn" in already_drawn_reply("show_table")
    True
    """
    return json.dumps({"problems": [
        f"{name} is not run: the picture of this data is already drawn for you"],
        "next": "write your answer now in words and call no more drawing tools for this data"})


def over_limit_reply(name: str, limit: int) -> str:
    """What a drawing call past its limit is answered with: a refusal in the words a refused
    drawing call already uses, so nothing is drawn from it.

    >>> over_limit_reply("show_table", 2)[:14]
    '{"problems": ['
    """
    return json.dumps({"problems": [
        f"{name} was already called {limit} times in this answer and is not run again"],
        "next": "write your answer now as plain text and call no more tools"})


def _planned(selected: Sequence[str], plan: ToolPlan | None) -> list[str]:
    """The profile's namespaces the plan keeps, in the profile's order.

    (("logs", "analytics"), None) -> both ; (the same, a plan for {"analytics"}) -> ["analytics"]
    """
    return [name for name in selected if plan is None or name in plan.groups]


class ToolRegistry:
    """Holds every namespace; a profile reaches only the tools of the namespaces it lists.

    Example, the registry of the Teams consumer holds five namespaces:
        logs, analytics, logspace, presentation, actions
    The analytics profile lists some of them; `bind` gives a run only those tools, each wrapped
    so that the tenant comes from the run's context and every call lands on the run's trace:
        model calls aggregate_releases(site="BRI") -> the runner reads for tenant "acme"
        whatever the arguments say -> result returned, one trace entry, one agent.tool log line
    """

    def __init__(self, namespaces: Iterable[Namespace] = ()):
        self._namespaces: dict[str, Namespace] = {}
        for namespace in namespaces:
            self.register(namespace)

    def register(self, namespace: Namespace) -> None:
        """(a new name) -> registered ; (a name already registered) -> ValueError"""
        if namespace.name in self._namespaces:
            raise ValueError(f"namespace {namespace.name!r} is already registered")
        self._namespaces[namespace.name] = namespace

    def with_namespaces(self, extra: Iterable[Namespace]) -> ToolRegistry:
        """A copy holding these namespaces too, for one run; this registry is unchanged.

        (registry of logs and analytics, the tenant's mcp.tasks) -> a registry of all three ;
        (mcp.tasks named like a registered namespace) -> ValueError
        """
        copy = ToolRegistry(self._namespaces.values())
        for namespace in extra:
            copy.register(namespace)
        return copy

    def namespaces(self) -> tuple[str, ...]:
        """The registered names in order: (logs, then analytics) -> ("logs", "analytics")."""
        return tuple(self._namespaces)

    def offered(
        self, selected: Sequence[str], plan: ToolPlan | None = None
    ) -> tuple[ToolSpec, ...]:
        """The specs a profile may use: its namespaces in its order, each namespace in spec order.
        With a plan, only the planned groups among them, and a command's group cut to its tool.

        (("logs", "analytics")) -> 17 specs ; (("nope",)) -> ValueError ;
        (("logs", "logspace")) -> ValueError, both expose get_transaction ;
        (("logs", "analytics"), a plan for {"analytics", "actions"}) -> the analytics specs only:
        a plan can never add a group the profile does not have
        """
        # Step 1: Refuse what the profile cannot mean, so that a typo in a profile fails when the
        # runtime is built rather than as an empty tool list at the first question.
        unknown = [n for n in selected if n not in self._namespaces]
        if unknown:
            raise ValueError(
                f"unknown namespace(s) {unknown}; the namespaces are {list(self._namespaces)}"
            )
        if len(set(selected)) != len(selected):
            raise ValueError(f"a namespace is selected twice in {list(selected)}")
        # Step 2: Refuse two namespaces that expose one model-visible name, because the model
        # would call one of them and the runner could not know which.
        owner: dict[str, str] = {}
        specs: list[ToolSpec] = []
        for name in selected:
            for spec in self._namespaces[name].specs:
                if spec.name in owner:
                    raise ValueError(
                        f"tool {spec.name!r} is exposed by both {owner[spec.name]!r} and "
                        f"{name!r}; a profile cannot select both"
                    )
                owner[spec.name] = name
                specs.append(spec)
        if plan is None:
            return tuple(specs)
        # Step 3: Narrow to the plan after the profile was checked whole, so that the plan can
        # only take tools away. A command's own tool replaces the rest of the group that owns
        # it, otherwise one command would show the model every tool that writes.
        command_group = owner.get(plan.command_tool) if plan.command_tool else None
        return tuple(
            spec for spec in specs
            if spec.namespace in plan.groups
            and (spec.namespace != command_group or spec.name == plan.command_tool)
        )

    def tool_text(self, selected: Sequence[str], plan: ToolPlan | None = None) -> str:
        """The text the model is given for these namespaces: the non-empty texts, one per line.

        (("logs", "analytics")) -> the analytics text alone, logs has none ;
        with a plan -> the texts of the planned groups only
        """
        self.offered(selected)
        return "\n".join(
            self._namespaces[n].tool_text for n in _planned(selected, plan)
            if self._namespaces[n].tool_text
        )

    def permitted(
        self, selected: Sequence[str], request: AgentRequest
    ) -> tuple[tuple[ToolSpec, ...], tuple[str, ...]]:
        """The specs this request is shown, and the names of the planned ones left out because
        the person lacks their permission.

        (the profile's namespaces, a request with no plan) -> (every spec, ()) ;
        (a plan for the write group, a person who may only ask) -> (the reminder tool and the
        tools needing nothing, ("propose_create_user", ...))
        """
        # The request's plan, when the orchestrator made one, narrows the profile's tools; the
        # model is shown nothing the plan left out.
        plan = request.tool_plan
        planned = self.offered(selected, plan)
        # A tool the person may not use is left out before the model sees anything, and its
        # name is kept: the run can then say "you may not do that" instead of pretending the
        # tool does not exist. The check inside each tool stays the real boundary.
        # Only a planned run is cut: with routing off there is no plan, and a run is bound
        # exactly as it always was. A planned run whose caller's permissions are not known
        # fails closed: it is shown no tool that needs a permission.
        allowed = request.allowed_permissions or frozenset()
        specs = tuple(
            spec for spec in planned
            if plan is None or spec.needs is None or spec.needs in allowed
        )
        return specs, tuple(spec.name for spec in planned if spec not in specs)

    def bind(
        self,
        context: ExecutionContext,
        request: AgentRequest,
        selected: Sequence[str],
        *,
        trace: RunTrace | None = None,
    ) -> ToolSet:
        """The tools for one run, each wrapped with the executor, plus the text and the description.

        (context for acme, request, ("logs", "analytics")) -> ToolSet(17 tools, the text, None) ;
        with trace= -> every call is recorded on it
        """
        plan = request.tool_plan
        specs, withheld = self.permitted(selected, request)
        # The first namespace that can describe its records does, before any model call, so a
        # refusal (a logspace request without a timezone) happens here and not mid-run.
        description = None
        for name in _planned(selected, plan):
            namespace = self._namespaces[name]
            if namespace.describe is not None:
                description = namespace.describe(context, request)
                break
        counts: dict[str, int] = {}
        tools = tuple(
            wrap_tool(
                spec.as_dict(),
                self._executor(self._namespaces[spec.namespace], spec, context, request, trace,
                               counts),
            )
            for spec in specs
        )
        return ToolSet(
            tools=tools, tool_text=self.tool_text(selected, plan), scope_description=description,
            call_counts=counts, withheld=withheld,
        )

    @staticmethod
    def _executor(
        namespace: Namespace,
        spec: ToolSpec,
        context: ExecutionContext,
        request: AgentRequest,
        trace: RunTrace | None,
        counts: dict[str, int] | None = None,
    ):
        """The runner `wrap_tool` calls: tenant from the context, the spec's cap, one log line,
        one entry on the run's trace.

        (aggregate_releases, args site="BRI") -> the rows as a JSON string ;
        (a tool with timeout 20 s that hangs) -> '{"error": "... did not finish within 20s ..."}' ;
        (show_table a second time, limit 1) -> a refusal the model reads, nothing drawn ;
        (show_table a third time) -> ToolLoopStopped, the draft ends with what was drawn
        """

        async def run(name: str, args: Mapping[str, Any]) -> str:
            # Step 0: A tool with a limit is not run past it. The first call too many is told
            # to stop, so a model that miscounted can still finish; one more ends the loop,
            # because on 27 Nov 2026 a model redrew one table nine times until the run timed out.
            if spec.max_calls_per_run is None and counts is not None:
                # a tool without a limit (a data read, an action) is new work, and what it
                # brought may be drawn: the model was not just redrawing the same thing
                counts.clear()
            if spec.max_calls_per_run is not None and counts is not None:
                counts[name] = counts.get(name, 0) + 1
                # after a result whose picture the page draws itself, a table or chart of it gets
                # no try at all (chunk 259: one run in three still spent 40 s on refused tables)
                is_drawn = spec.refused_when_already_drawn and counts.get(_DRAWN)
                allowed = 0 if is_drawn else spec.max_calls_per_run
                if counts[name] > allowed + 1:
                    raise ToolLoopStopped(name)
                if counts[name] > allowed:
                    if trace is not None:
                        trace.record_event("already_drawn" if is_drawn else "drawing_limit", name)
                    return already_drawn_reply(name) if is_drawn else over_limit_reply(name, allowed)
            # Step 0a: Check the arguments against the tool's own form before its code runs,
            # so that a value the tool does not take never reaches its code; the model reads
            # what was wrong and can call again (chunk 398). It comes after the limit above,
            # so that a model repeating a refused call is still stopped.
            args, problems = checked_arguments(spec.input_schema, args)
            if problems:
                refusal = json.dumps({"error": f"The arguments do not fit {name}: "
                                      + "; ".join(problems) + ". Correct them and call again."})
                if trace is not None:
                    trace.record_tool(namespace=namespace.name, name=name, args={},
                                      result=refusal, ms=0, ok=False,
                                      sensitive_args=spec.sensitive_args)
                return refusal
            # Step 0b: Check a governed call against the caller's scope before its code runs, so
            # that access never rests on each tool remembering to check it (Gate 2 step J): a
            # namespace that declares no check has its governed calls refused.
            if spec.governed_definition is not None:
                refusal = await _authorized(namespace, context, request, name, args)
                if refusal is not None:
                    if trace is not None:
                        trace.record_tool(namespace=namespace.name, name=name, args=args,
                                          result=refusal, ms=0, ok=False,
                                          sensitive_args=spec.sensitive_args)
                    return refusal
            # The runner may leave notes beside its call (the tables it read); they are collected
            # per call here, so two calls of one run never share them.
            with collecting_call_notes() as notes:
                started = time.monotonic()
                ok = False
                result = ""
                try:
                    # Step 1: Join the tenant from the context, never from the arguments, so that
                    # which tenant a tool reads for is never a model decision.
                    call = namespace.runner(context, request, name, args)
                    # Step 2: Cap the call when the spec says so, because a tool that hangs must
                    # cost one failed call, not the whole run's deadline.
                    if spec.timeout_seconds is not None:
                        try:
                            result = await asyncio.wait_for(call, timeout=spec.timeout_seconds)
                        except asyncio.TimeoutError:
                            result = json.dumps(
                                {
                                    "error": f"{name} did not finish within "
                                    f"{spec.timeout_seconds:g}s and was stopped"
                                }
                            )
                    else:
                        result = await call
                    # a governed tool's success must name its published definition, otherwise
                    # it is withheld before the model reads it (Gate 2 step J)
                    result = checked_governed_result(spec.governed_definition, name, result)
                    ok = not result.lstrip().startswith('{"error"')
                    # a data result whose picture the page draws itself is remembered, so a table
                    # or chart of it is refused at once; the next data read forgets it
                    if (spec.max_calls_per_run is None and counts is not None and ok
                            and ALREADY_DRAWN_MARKER in result):
                        counts[_DRAWN] = 1
                    return result
                except Exception as exc:  # noqa: BLE001 - recorded, then left to the loop
                    result = json.dumps({"error": f"{type(exc).__name__}: {exc}"})
                    raise
                finally:
                    # Step 3: One line per call with its timing, so a slow or failing tool is
                    # visible per tenant and per request without reading the whole trace.
                    ms = int((time.monotonic() - started) * 1000)
                    logger.info("agent.tool ns=%s name=%s ms=%d ok=%s",
                                namespace.name, name, ms, ok)
                    # Step 4: Record the raw call on the run's trace, because the record is redacted
                    # and capped once, when the run finishes, not here.
                    if trace is not None:
                        trace.record_tool(
                            namespace=namespace.name,
                            name=name,
                            args=args,
                            result=result,
                            ms=ms,
                            ok=ok,
                            sensitive_args=spec.sensitive_args,
                            notes=notes,
                            is_write=spec.cost_class == "write",
                        )

        return run


async def _authorized(namespace: Namespace, context: ExecutionContext, request: AgentRequest,
                      name: str, args: Mapping[str, Any]) -> str | None:
    """None when the governed call may run, else its refusal as a tool error.

    (a namespace whose check allows) -> None ; (a check that refuses with site_mismatch) ->
    '{"error": ..., "unsupported": "site_mismatch", "detail": ...}' ; (no check) -> refusal
    """
    if namespace.authorize is None:
        return json.dumps({"error": f"{name} is governed and no scope check is declared for "
                                    f"{namespace.name}; it was not run"})
    refusal = await namespace.authorize(context, request, name, args)
    # the refusal keeps its stable reason, so the answer can say why (second review of step J)
    return None if refusal is None else bare_refusal(dict(refusal))
