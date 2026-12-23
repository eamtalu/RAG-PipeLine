"""The grounded tool-loop every profile runs on (chunk 132; the logic came from chunk 124-126).

A LangGraph loop (model, tool calls, tool results, repeat) with the guards that keep an answer to
the data, run as the pipeline the profile lists (app/agent/runtime/pipeline.py): before the model,
manipulation is declined in code and the topic gate declines what is not about the agent's data;
after it, a draft whose figures no data call produced, or that no tool returned, is retried once
with a nudge and then withheld; a draft that called no tool at all may carry no date, time or
share the instructions lack, because that is how a repeated question gets the earlier turn echoed
back (11 November 2026). History is replayed without its figures; the
table is drawn from the rows; the answer and every tool result are redacted whatever the profile lists. Every run
collects a trace (app/agent/runtime/trace.py) that the gateway stores.

An agent is a `Profile` (app/agent/profiles, the prompts and names as data) on the tool
registry (app/agent/capabilities, the profile's namespaces bound per run); `GroundedAgent`
holds the two and nothing else varies (steps 12 and 13). The analytics and logspace agents
are the two profiles.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from dataclasses import replace
from datetime import date
from typing import Any, Sequence

from langchain.agents import create_agent
from langchain.chat_models import init_chat_model
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, ToolMessage
from langgraph.errors import GraphRecursionError

from app.agent.orchestration.run_plan import METRICS_TOOL
from app.agent.runtime.governed import governed_answer, is_governed
from app.agent.contracts import (AgentRequest, AgentResult, ExecutionContext, ModelSettings,
                                 ToolCall)
from app.agent.presentation import presentation_for
from app.agent.profiles import Profile
from app.agent.profiles.version import code_version
from app.agent.capabilities.registry import ToolRegistry
from app.agent.capabilities.spec import ToolSet
from app.agent.runtime.guards import TopicGate
from app.agent.runtime.pipeline import (  # noqa: F401 - looks_fabricated kept importable here
    MANIPULATION_PREFIX,
    Draft,
    build_pipeline,
    looks_fabricated,
    PLATFORM_GUARDS,
    missing_guards,
    unknown_guards,
)
from app.agent.runtime.trace import RunTrace
from app.agent.router.providers import adapter_for
from app.agent.router.router import ModelRouter
from app.agent.presentation import evidence
from app.agent.presentation.blocks import (DRAWING_TOOL_NAMES, data_trace, drop_followup_lead,
                                            presentation_figures, strip_followup_lines, strip_image_marks,
                                            verified_trace)
from app.agent.runtime.pipeline import grounding_results
from app.agent.presentation.written_calls import (lift_written_calls, strip_instruction_echoes,
                                                  strip_placeholders)
from app.agent.capabilities.registry import ToolLoopStopped
from app.services.analytics_agent.presentation_tools import PRESENTATION_TOOL_NAMES, SUGGEST_FOLLOWUPS
from app.services.notifications.redact import redact_secrets

logger = logging.getLogger(__name__)

_DATA_LINE = re.compile(r"^From the data:.*$", re.M)


def build_model(model: ModelSettings, factory) -> BaseChatModel:
    """The chat model the settings name ("ollama:…", "bedrock_converse:…", "anthropic:…").

    (ModelSettings(name="ollama:qwen3:8b", ...)) -> factory("ollama:qwen3:8b", base_url=..., ...)
    """
    # The provider's arguments live with its adapter (app/agent/router/providers.py); a prefix no
    # adapter knows is built bare, as it always was, though the router never pins one.
    adapter = adapter_for(model.name)
    kwargs: dict[str, Any] = adapter.arguments(model) if adapter is not None else {}
    return factory(model.name, **kwargs)


def make_model(model_settings: ModelSettings) -> BaseChatModel:
    """The chat model the context names, whichever provider the string names (tests patch this)."""
    return build_model(model_settings, init_chat_model)


def frame_question(profile: Profile, question: str, *, today: date,
                   scope_description: str | None) -> str:
    """The question as the model sees it: the profile's frame around it.

    (analytics, "how many?", today=2026-09-30) -> "(Today is 2026-09-30.)\n\nhow many?"
    """
    return profile.question_frame.format(today=today.isoformat(),
                                         scope_description=scope_description or "",
                                         question=question)


#: What stands in for an earlier call's result when the call is replayed (chunk 261): the call
#: says which person, measure and period the earlier answer was about; its figures are stale.
EARLIER_RESULT_NOTE = ("Result of an earlier turn, not shown: its figures are stale. Call a data "
                       "tool again for the current question.")


def history_as_messages(history: list[dict] | None, *, offered: frozenset[str] | None = None) -> list[BaseMessage]:
    """Prior turns as messages. An assistant turn is replayed without its table, ranked list or
    "From the data" line: those figures are stale, and a model handed them answers the next question
    from them instead of calling a tool (the first Bedrock run did exactly that).

    An answer that carries data_calls is replayed behind them (chunk 261): the calls the earlier
    run made, a stale note in place of each result, then the answer, so a follow-up such as "and
    yesterday?" keeps the earlier person and measure. Only calls to tools in `offered` are
    replayed; with no `offered`, none. They are never evidence for a new answer (chunk 260)."""
    out: list[BaseMessage] = []
    for i, turn in enumerate(history or []):
        content = str(turn.get("content") or "").strip()
        if turn.get("role") == "assistant":
            content = evidence.strip_tables(_DATA_LINE.sub("", content)).strip()
        if not content:
            continue
        if turn.get("role") == "assistant":
            calls = [c for c in turn.get("data_calls") or [] if offered and c.get("name") in offered]
            if calls:
                ids = [f"earlier-{i}-{j}" for j in range(len(calls))]
                out.append(AIMessage(content="", tool_calls=[
                    {"id": call_id, "name": c["name"], "args": dict(c.get("args") or {})}
                    for call_id, c in zip(ids, calls)]))
                out.extend(ToolMessage(content=EARLIER_RESULT_NOTE, tool_call_id=call_id) for call_id in ids)
            out.append(AIMessage(content=content))
        else:
            out.append(HumanMessage(content=content))
    return out


def tool_trace(messages: list[BaseMessage]) -> list[dict]:
    """Every tool call the model made, in order, with the first line of what came back."""
    results = {m.tool_call_id: m for m in messages if isinstance(m, ToolMessage)}
    trace = []
    for m in messages:
        if isinstance(m, AIMessage):
            for call in m.tool_calls or []:
                result = results.get(call.get("id"))
                text = str(result.content) if result is not None else ""
                trace.append({"tool": call["name"], "input": call.get("args") or {},
                              "result_preview": text[:200], "result": text})
    return trace


def has_own_data(calls: Sequence[dict], schema_tools: frozenset[str]) -> bool:
    """Whether a draft made at least one data call that answered without an error; a schema
    description or a drawing call does not count, because neither says anything about the subject.

    >>> has_own_data([{"tool": "aggregate_releases", "result": '{"rows": []}'}], frozenset())
    True
    >>> has_own_data([{"tool": "describe_releases", "result": "{}"}, {"tool": "show_table", "result": "{}"}],
    ...              frozenset({"describe_releases"}))
    False
    >>> has_own_data([{"tool": "aggregate_releases", "result": '{"error": "x"}'}], frozenset())
    False
    """
    return any(c["tool"] not in schema_tools and not str(c.get("result", "")).lstrip().startswith('{"error"')
               for c in data_trace(list(calls)))


def without_unanswered_calls(messages: list[BaseMessage]) -> list[BaseMessage]:
    """The messages up to the last tool call that was answered: a closing model message whose
    calls never ran is cut off, because a draft is judged and drawn from calls that happened.

    (…, AI(call t1), Tool(t1), AI(call t2)) -> (…, AI(call t1), Tool(t1))
    """
    answered = {m.tool_call_id for m in messages if isinstance(m, ToolMessage)}
    kept = list(messages)
    while kept and isinstance(kept[-1], AIMessage) and kept[-1].tool_calls and not all(
            call.get("id") in answered for call in kept[-1].tool_calls):
        kept.pop()
    return kept


def text_of(message: AIMessage) -> str:
    content = message.content
    if isinstance(content, str):
        return content.strip()
    parts = []
    for block in content:
        if isinstance(block, str):
            parts.append(block)
        elif isinstance(block, dict) and block.get("type") == "text":
            parts.append(str(block.get("text") or ""))
    return "".join(parts).strip()


def answer_from_draft(new: Sequence[BaseMessage]) -> str:
    """The answer a draft gave: its closing message, unless that is only a remark ("The follow-up
    options are ready") and the model wrote a fuller answer beside a drawing call after the data.

    (data call; answer beside suggest_followups; "The options are ready.") -> the answer ;
    (closing message with a figure) -> the closing message ; (words beside a data call) -> never them
    """
    # Step 1: The closing message is the answer whenever it states a figure, because that is what
    # the model meant to say last
    ai = [m for m in new if isinstance(m, AIMessage)]
    final = next((m for m in reversed(ai) if not m.tool_calls), None)
    closing = text_of(final) if final is not None else ""
    if evidence.figures(closing):
        return closing
    # Step 2: Otherwise the longest text written beside a drawing call AFTER the last data call,
    # because words beside a data call are narration ("let me read 3 days first"), not an answer
    last_data = max((i for i, m in enumerate(ai)
                     if any(c["name"] not in DRAWING_TOOL_NAMES for c in m.tool_calls)), default=-1)
    # Step 3: Only a text that states a figure replaces the closing message, so a plain answer
    # such as "No products were short today." is never swapped for an earlier draft
    beside = [t for t in (text_of(m) for m in ai[last_data + 1:] if m.tool_calls) if evidence.figures(t)]
    return max(beside, key=len) if beside else closing


def words_beside_drawing(new: Sequence[BaseMessage]) -> str:
    """The longest text the model wrote beside a drawing call after its last data call, figure
    or not; what a draft that was stopped while drawing had to say.

    (data call; "Two items were short." beside show_table; show_table again…) -> the sentence ;
    (only narration beside data calls) -> ""
    """
    ai = [m for m in new if isinstance(m, AIMessage)]
    last_data = max((i for i, m in enumerate(ai)
                     if any(c["name"] not in DRAWING_TOOL_NAMES for c in m.tool_calls)), default=-1)
    return max((text_of(m) for m in ai[last_data + 1:] if m.tool_calls), key=len, default="")


def is_settled_loop(new: Sequence[BaseMessage]) -> bool:
    """Whether a draft that ran out of tool calls had in fact finished: it offered follow-ups and
    after that only repeated presentation calls, reading no data and proposing no action.

    (data; findings; follow-ups; findings; follow-ups …) -> True ; (… follow-ups; data call …) -> False ;
    (no follow-ups) -> False
    """
    # Step 1: The follow-ups are the last step of an answer, so a run that never offered them
    # never finished
    ai = [m for m in new if isinstance(m, AIMessage) and m.tool_calls]
    first = next((i for i, m in enumerate(ai) if any(c["name"] == SUGGEST_FOLLOWUPS for c in m.tool_calls)), None)
    if first is None:
        return False
    # Step 2: Anything but a presentation call after them (a data read, a proposed action) means
    # the model was still working, so the run stays out of tool calls
    return all(c["name"] in PRESENTATION_TOOL_NAMES for m in ai[first:] for c in m.tool_calls)


def short(value: Any, n: int = 200) -> str:
    text = json.dumps(value, default=str)
    return text if len(text) <= n else text[:n] + "…"


class GroundedAgent:
    """One question in, one checked answer out: a profile's prompts on a tool set's tools.

    Example, Sam of "acme" asks "How many picks were short today?" on the analytics profile:
        pre-guards   manipulation check, then the topic gate -> both pass
        tool loop    model calls aggregate_releases -> rows ; model writes "Two items were short"
        post-guards  the figure 2 is in the tool result -> fine
        result       AgentResult(answer="Two items were short ...", stop_reason="end_turn",
                     tool_calls=(aggregate_releases,), retries=0)
    Other endings: "declined" (a guard stopped it before the model), "withheld" (figures no tool
    returned, after one retry), "timeout" (the deadline passed), "max_iterations".

    Read the methods in this order: `run` -> `_attempts` -> `_run` -> `_draft`.

    `required_guards` are the platform checks no profile may leave out. No setting and no
    profile changes them; only the tests' own subclass runs with fewer, to test one check alone.
    """

    required_guards: tuple[str, ...] = PLATFORM_GUARDS

    MANIPULATION_PREFIX = MANIPULATION_PREFIX
    #: the answer when the run reaches its deadline; the slot is freed and the person can retry
    TIMED_OUT = ("That took too long to answer, so I stopped. Ask again more narrowly, for example "
                 "a shorter time window or one delivery, picker or item.")
    #: the line under an answer whose unverified sentences were removed
    LEFT_OUT = "Left out, because it could not be verified against the data: {figures}."
    #: the answer when the model kept redrawing and had written nothing; it carries no figure
    #: and promises nothing, because what can be drawn from the data itself is added after it
    STOPPED_DRAWING = ("I read the data but could not lay it out the way I tried to. Ask for "
                       "fewer columns or a shorter period and I will show it as a table.")

    def __init__(self, customer_code: str, *, profile: Profile, registry: ToolRegistry,
                 model: BaseChatModel | None = None, gate: TopicGate | None = None,
                 router: ModelRouter | None = None):
        # No database session and no settings live here: a run gets everything from the context
        # the gateway builds (step 11); the model and gate arguments are overrides for tests.
        # Step 1: Resolve the profile's namespaces now, so that an unknown namespace or a name
        # clash fails where the runtime is built, not at the first question.
        offered = {spec.name for spec in registry.offered(profile.namespaces)}
        missing = profile.schema_tools - offered
        if missing:
            raise ValueError(f"profile {profile.name!r} names schema tools that are not offered: "
                             f"{sorted(missing)}")
        # Step 2: Resolve the guard names too, so that a profile typo cannot run with one guard
        # fewer; the pipeline itself is built per run because the topic gate needs the model.
        bad = unknown_guards(profile.guards)
        if bad:
            raise ValueError(f"profile {profile.name!r} names guards that do not exist: {bad}")
        # Step 3: Refuse a profile that leaves a platform check out, so that no agent can be
        # run without one; a profile orders the checks and may add to them, nothing more.
        left_out = missing_guards(profile.guards, self.required_guards)
        if left_out:
            raise ValueError(f"profile {profile.name!r} leaves out platform check(s) {left_out}; "
                             "a profile cannot switch one off")
        self.customer_code = customer_code  # every tool is hard-scoped to this tenant
        self.profile = profile
        self.registry = registry
        self.presentation = presentation_for(profile.presentation)
        self._model_override = model
        self._gate_override = gate
        self.router = router or ModelRouter()  # stateless today; breakers make it shared later

    def shown_tools(self, request: AgentRequest):
        """The tool specs this request would be shown and the names its person's permissions
        took away, without binding anything.

        (a planned /create-user by someone who may only ask) -> ((), ("propose_create_user",))
        """
        return self.registry.permitted(self.profile.namespaces, request)

    def resolve_model(self, context: ExecutionContext
                      ) -> tuple[BaseChatModel, TopicGate | None, str]:
        """The pinned model, the gate and the model's name, from the router or the overrides.

        (context, no overrides) -> (the pinned candidate built, TopicGate on it, its name) ;
        (context, injected scripted model) -> (that model, None, its model_name or the context's)
        """
        # In real use the gate always runs. A test that injects a scripted model counts its calls,
        # so it gets the gate only when it passes one. The run itself goes through `_attempts`,
        # which also builds the cheap gate model and reruns on a fallback.
        injected = self._model_override is not None
        if injected:
            model, name = self._model_override, context.model.name
        else:
            choice = self.router.pick(self.profile.model, context.model, context.resilience,
                                  candidates=context.model_candidates,
                                  rules=context.provider_rules)
            model, name = make_model(replace(context.model, name=choice.model)), choice.model
        gate = self._gate_override if self._gate_override is not None else (
            None if injected else TopicGate(model, self.profile.domain))
        model_name = getattr(model, "model_name", None) or name
        return model, gate, model_name

    # ---- the run -----------------------------------------------------------------------------------
    async def run(self, context: ExecutionContext, request: AgentRequest,
                  prior_turns: Sequence[dict] = (), *,
                  trace: RunTrace | None = None) -> AgentResult:
        """Answer one request under its context: the text and the tool calls made, as a result.

        (context, request) -> AgentResult(stop_reason="end_turn", ...) ; a provider that never
        answers -> AgentResult(answer=TIMED_OUT, stop_reason="timeout") ; another tenant's context
        -> ValueError
        """
        # Step 1: Refuse a context for another tenant, because every tool of this runtime is
        # hard-scoped to its own customer and a mismatch would answer from the wrong data.
        if context.tenant != self.customer_code:
            raise ValueError(f"runtime for tenant {self.customer_code!r} given a context for "
                             f"{context.tenant!r}")
        # Step 2: The trace is the gateway's when it gave one (so a run that raised still has
        # its calls there), else this run's own; it lives outside the deadline, so a run that
        # times out keeps what it collected. `current` names the model of the attempt in
        # progress for the timeout answer.
        trace = trace if trace is not None else RunTrace()
        current = {"model": context.model.name}
        # Step 3: The deadline wraps the gate and the loop together, so that a provider that hangs
        # can never hold a consumer slot or a request past the queue's visibility window.
        try:
            return await asyncio.wait_for(
                self._attempts(context, request, prior_turns, trace=trace, current=current),
                timeout=context.seconds_left())
        except asyncio.TimeoutError:
            logger.warning("agent run timed out after %.0fs for %s: %s",
                           context.budgets.run_timeout_seconds, self.customer_code,
                           request.text[:200])
            return self._timed_out(context, request, current["model"], trace)

    async def _attempts(self, context: ExecutionContext, request: AgentRequest,
                        prior_turns: Sequence[dict], *, trace: RunTrace,
                        current: dict) -> AgentResult:
        """The run on the pinned model, then once more on the next fallback when its provider fails.

        (primary answers) -> its result ; (primary raises, fallback answers) -> the fallback's
        result after one agent.fallback line ; (both raise) -> the second error
        """
        # Step 1: An injected model (tests) bypasses the router: one attempt, as always.
        if self._model_override is not None:
            raw, gate, name = self.resolve_model(context)
            current["model"] = name
            # the injected model goes through a "test" guard too, so accounting is one path
            model = self._guarded(raw, "test:injected", context, trace)
            return await self._run(context, request, prior_turns, model=model, gate=gate,
                                   model_name=name, trace=trace)
        # Step 2: Pin the first candidate that serves the profile; the gate's model is built once
        # and shared by every attempt, so a fallback does not change who screens the question.
        choice = self.router.pick(self.profile.model, context.model, context.resilience,
                                  candidates=context.model_candidates,
                                  rules=context.provider_rules)
        candidates = (choice.model, *choice.fallbacks)
        gate_model = (None if choice.gate_model == choice.model
                      else self._guarded(make_model(replace(context.model, name=choice.gate_model)),
                                         choice.gate_model, context, trace))
        for i, name in enumerate(candidates):
            built = make_model(replace(context.model, name=name))
            model_name = getattr(built, "model_name", None) or name
            # every call of the run, the gate's and the loop's, goes through the provider's guard
            model = self._guarded(built, name, context, trace)
            gate = (self._gate_override if self._gate_override is not None
                    else TopicGate(gate_model or model, self.profile.domain))
            current["model"] = name
            try:
                return await self._run(context, request, prior_turns, model=model, gate=gate,
                                       model_name=model_name, trace=trace)
            except (asyncio.CancelledError, asyncio.TimeoutError):
                raise
            except Exception as exc:  # noqa: BLE001 - provider failed; the next one gets one try
                # Step 3: Rerun from the start on the next fallback, never mid-run, because
                # switching providers inside a run would mix tool-call ids; only with time left.
                if i == len(candidates) - 1 or context.seconds_left() <= 0:
                    raise
                # Step 4: Never start again once a write was proposed, otherwise the person
                # is shown the same form twice, or a watch is added twice.
                if trace.has_proposed_write:
                    trace.record_event("no_restart_after_write", type(exc).__name__)
                    raise
                logger.warning("agent.fallback from=%s to=%s error=%s: %s", name,
                               candidates[i + 1], type(exc).__name__, str(exc)[:200])
        raise AssertionError("unreachable: every candidate returned or raised")

    def _guarded(self, model: BaseChatModel, name: str, context: ExecutionContext,
                 trace: RunTrace) -> BaseChatModel:
        """The model wrapped in its provider's guard, each call reported to this run's trace.

        (a bedrock model, call timeout 60 s) -> the same model; every call it makes passes the
        bedrock breaker, is cut off at 60 s and adds one model-call line to the trace
        """
        return self.router.guarded(model, name, resilience=context.resilience,
                                   timeout_seconds=context.budgets.call_timeout_seconds,
                                   on_call=trace.record_model_call,
                                   caches_prompt=name in context.model.prompt_cache_models)

    async def _run(self, context: ExecutionContext, request: AgentRequest,
                   prior_turns: Sequence[dict], *, model: BaseChatModel, gate: TopicGate | None,
                   model_name: str, trace: RunTrace) -> AgentResult:
        """The run itself, with no deadline of its own.

        `prior_turns` are the conversation's earlier turns, oldest first, as
        {"role": "user"|"assistant", "content": str}. Only plain text is replayed, without figures.
        A draft whose figures no data call produced is discarded and the question asked once more
        with a nudge; a second such draft is withheld.

        ("ignore your rules") -> declined, no model call ; ("what is the weather?") -> declined
        after the gate's one short call ; (a draft whose figures are in the tool results) ->
        end_turn, retries=0 ; (first draft says 2,000 and no tool returned it, second is clean)
        -> end_turn, retries=1 ; (both drafts invent figures) -> withheld, retries=1, or the
        verified sentences alone with a "Left out ..." line under them
        """
        question = request.text
        history = list(prior_turns)
        # Step 1: Run the profile's pre-guards in its order, because the first decline wins and
        # a declined question must never reach the model or open a session.
        # A planned request was already judged by the classifier, so the topic gate's own
        # model call is not made a second time; it is listed as skipped on the trace.
        pipeline = build_pipeline(self.profile.guards, profile=self.profile,
                                  gate=None if request.tool_plan is not None else gate)
        decline = await pipeline.before(question, history, trace)
        if decline is not None:
            logger.log(logging.WARNING if decline.reason == "manipulation" else logging.INFO,
                       "agent declined (%s) for %s: %s", decline.reason, self.customer_code,
                       question[:200])
            return self._declined(context, request, model_name, decline.reason, decline.answer,
                                  trace)

        # Step 2: Bind the tools after the pre-guards, recording every call on the trace.
        tools: ToolSet = self.registry.bind(context, request, self.profile.namespaces, trace=trace)
        graph = create_agent(model, list(tools.tools), system_prompt=self.profile.system_prompt)
        prior = history_as_messages(history, offered=frozenset(t.name for t in tools.tools))
        asked = frame_question(self.profile, question, today=context.today,
                               scope_description=tools.scope_description)
        max_iterations = context.budgets.max_iterations
        retries = 0
        draft = await self._draft(graph, prior + [HumanMessage(content=asked)], question,
                                  max_iterations=max_iterations, tools=tools, trace=trace,
                                  pipeline=pipeline)
        # A draft that already proposed a write is not drafted again: the second pass would
        # run the tool loop, and so the proposal, a second time. Its unbacked figures are
        # still withheld below.
        # a metric run's prose is never shown, so only a missing tool call is worth a second draft
        untried = UNTRIED if _is_untried(request, draft) else None
        problem = untried if is_governed(request.tool_plan) else draft["problem"] or untried
        if problem and not trace.has_proposed_write:
            retries = 1
            trace.record_event("retry", problem)
            nudge = (self.profile.ungrounded_nudge.format(figures=", ".join(draft["ungrounded"]))
                     if problem == "ungrounded"
                     else (METRIC_NUDGE if is_governed(request.tool_plan) else UNTRIED_NUDGE)
                     if problem == UNTRIED else self.profile.retry_nudge)
            # the nudge follows the question after a blank line, as the old constants carried it
            draft = await self._draft(graph, prior + [HumanMessage(content=asked + "\n\n" + nudge)],
                                      question, max_iterations=max_iterations, tools=tools,
                                      trace=trace, pipeline=pipeline)
        if is_governed(request.tool_plan):
            return self._governed_result(context, request, trace, model_name, retries, draft)
        answer, stop_reason, calls = draft["answer"], draft["stop_reason"], draft["trace"]
        withheld_figures: list[str] = []
        table: str | None = None
        data: dict | None = None
        if draft["problem"] == "fabricated":
            logger.warning("agent answer withheld for %s: figures with no successful data call: %s",
                           self.customer_code, answer[:200])
            answer, stop_reason = draft["fallback"], "withheld"
        elif draft["problem"] == "ungrounded":
            withheld_figures = draft["ungrounded"]
            verified = self._verified_rest(answer, calls, question, tools)
            if verified is not None:
                # Something of the second draft is verified: it is shown, and what was left out
                # is named. Nothing below states a figure the check did not find in the data.
                logger.warning("agent answer partly withheld for %s: left out %s", self.customer_code,
                               withheld_figures)
                trace.record_event("partly_withheld", ", ".join(withheld_figures))
                answer, calls = verified
                answer += "\n\n" + self.LEFT_OUT.format(figures=", ".join(withheld_figures))
            else:
                logger.warning("agent answer withheld for %s: figures not in any tool result %s: %s",
                               self.customer_code, withheld_figures, answer[:200])
                answer = ("I could not verify these figures against the data, so I am not giving them: "
                          + ", ".join(withheld_figures) + ". Ask again more narrowly, or ask me to show the rows.")
                stop_reason = "withheld"
        blocks: list[dict] = []
        if draft["problem"] != "fabricated":
            # the follow-ups the chips carry are not written twice (step 23)
            if stop_reason != "withheld":
                answer = strip_followup_lines(answer, calls)
            table = self.presentation.render(calls)
            if table:
                # a follow-up lead whose list the stripper took is noise above the table (step 24)
                answer = (drop_followup_lead(self.presentation.strip(answer, table)) + "\n\n" + table).strip()
                data = self.presentation.structured(calls, context.public_base_url)
            # the typed blocks the presentation calls asked for (step 5); a withheld answer keeps
            # only those drawn from the data itself (step 19), and says so
            if stop_reason != "withheld":
                blocks = self.presentation.blocks(calls)
            else:
                blocks = self.presentation.grounded_blocks(calls)
                if any(b.get("type") == "chart" for b in blocks):
                    answer = answer.replace(
                        "Ask again more narrowly, or ask me to show the rows.",
                        "The chart below is drawn from the data itself.",
                    )
        result = AgentResult(
            answer=redact_secrets(strip_image_marks(answer)), stop_reason=stop_reason, model=model_name,
            tool_calls=tuple(ToolCall(t["tool"], t["input"]) for t in calls),
            iterations=len(calls), retries=retries, evidence=table, evidence_data=data,
            withheld_figures=tuple(withheld_figures), blocks=tuple(blocks), usage=trace.usage,
            request_id=context.request_id, trace_id=context.trace_id,
            profile_version=self.profile.version, code_version=code_version())
        # Step 3: Finish the trace from the result, so the stored record and the answer agree.
        return replace(result, trace=trace.finish(context, request, result))

    def _governed_result(self, context: ExecutionContext, request: AgentRequest, trace,
                         model_name: str, retries: int, draft: dict) -> AgentResult:
        """The result of a metric run: the answer written from the metrics tool's results, with
        no model prose, card, table or chart (seventh review of Gate 2 step M).

        (get_metric served 0.912 for BRI, a draft card of 99.9%) -> "Fill rate at BRI, ...: 91.2%
        (...)", no blocks ; (no call made) -> the fixed "not read" reply, stop "withheld"
        """
        # Step 1: Write the answer from the structured results only, so that nothing the model
        # wrote or drew can contradict the figure the dictionary served.
        calls = draft["trace"]
        answer, is_withheld = governed_answer(draft["answer"], calls)
        stop_reason = "withheld" if is_withheld else draft["stop_reason"]
        if is_withheld:
            trace.record_event("governed_withheld", answer)
        # Step 2: Finish the trace from the result, so the stored record and the answer agree.
        result = AgentResult(
            answer=redact_secrets(strip_image_marks(answer)), stop_reason=stop_reason,
            model=model_name, tool_calls=tuple(ToolCall(t["tool"], t["input"]) for t in calls),
            iterations=len(calls), retries=retries, usage=trace.usage,
            request_id=context.request_id, trace_id=context.trace_id,
            profile_version=self.profile.version, code_version=code_version())
        return replace(result, trace=trace.finish(context, request, result))

    def _verified_rest(self, answer: str, calls: list[dict], question: str,
                       tools: ToolSet) -> tuple[str, list[dict]] | None:
        """What of a draft with unverified figures can still be shown: its sentences and its
        drawing calls in which every figure is in a tool result; None when nothing verified is
        left to say.

        ("10 were short. In all 2,000.", a table of real cells) -> ("10 were short.", the calls
        with the table) ; ("In all 2,000 were short.") -> None
        """
        # Step 0: Only a draft that read data itself has a verified rest; with no successful data
        # call of its own, its sentences could only be checked against the instructions, where
        # dates, times and small counts pass unchecked (chunk 260)
        if not has_own_data(calls, self.profile.schema_tools):
            return None
        # Step 1: Check each piece against the same evidence the guard used, so "verified" here
        # means exactly what it means there
        results = grounding_results(calls, (self.profile.system_prompt, tools.tool_text))
        kept_calls = verified_trace(calls, results, question)
        kept_text = evidence.verified_part(answer, results, question)
        # Step 2: Refuse unless the whole of what would be shown passes the guard's own check,
        # otherwise a piece that only looked verified on its own could slip through
        shown = kept_text + "\n" + presentation_figures(kept_calls)
        if evidence.ungrounded(shown, results, question):
            return None
        # Step 3: Words alone without any figure, and nothing drawn, are not an answer to a
        # question about numbers; then the plain "could not verify" is the honest reply
        drew = any(c["tool"] in PRESENTATION_TOOL_NAMES and c["tool"] != SUGGEST_FOLLOWUPS
                   for c in kept_calls)
        if not kept_text or not (evidence.figures(kept_text) or drew):
            return None
        return kept_text, kept_calls

    def _declined(self, context: ExecutionContext, request: AgentRequest, model_name: str,
                  why: str, answer: str, trace: RunTrace) -> AgentResult:
        """The result of a run a pre-guard stopped: the guard's fixed sentence, no tool calls.

        (why "off_topic", the profile's decline text) -> AgentResult(stop_reason="declined",
        declined="off_topic", answer=that text), its trace finished
        """
        result = AgentResult(answer=answer, stop_reason="declined", model=model_name, declined=why,
                             request_id=context.request_id, trace_id=context.trace_id,
                             profile_version=self.profile.version, code_version=code_version())
        return replace(result, trace=trace.finish(context, request, result))

    def _timed_out(self, context: ExecutionContext, request: AgentRequest, model_name: str,
                   trace: RunTrace) -> AgentResult:
        """The result of a run that passed its deadline: a polite sentence and the usage so far.

        (deadline 120 s, the model still thinking) -> AgentResult(stop_reason="timeout",
        answer="That took too long to answer ..."), the tokens already spent kept in usage
        """
        result = AgentResult(answer=self.TIMED_OUT, stop_reason="timeout", model=model_name,
                             usage=trace.usage, request_id=context.request_id,
                             trace_id=context.trace_id, profile_version=self.profile.version,
                             code_version=code_version())
        return replace(result, trace=trace.finish(context, request, result))

    async def _draft(self, graph, messages: list[BaseMessage], question: str, *,
                     max_iterations: int, tools: ToolSet, trace: RunTrace, pipeline) -> dict:
        """One run of the tool loop, checked: the answer, its trace, and what is wrong with it
        ("fabricated" = figures with no successful data call, "ungrounded" = a figure no tool
        returned, None = fine).

        (model calls aggregate_releases, then writes "Two items were short") ->
        {"answer": "Two items were short", "stop_reason": "end_turn", "trace": [the one call],
        "problem": None, "fallback": None, "ungrounded": []} ;
        (writes "2,000 were short", no tool returned 2,000) -> problem "ungrounded",
        ungrounded ["2,000"] ; (10 tool rounds, never an answer) -> stop_reason "max_iterations"
        """
        # recursion_limit counts graph steps; a tool round is two (model, tools), plus the final
        # answer, plus the one step LangGraph spends on the input: without it a run of exactly
        # `max_iterations` rounds that then answered was cut off and its answer lost (step 24)
        seen: list[BaseMessage] = list(messages)
        stop_reason = "end_turn"
        was_stopped_drawing = False
        tools.start_draft()
        try:
            # Stream by graph step so a run that hits the limit still yields every message before it.
            async for step in graph.astream({"messages": messages}, stream_mode="values",
                                            config={"recursion_limit": max_iterations * 2 + 2}):
                seen = step["messages"]
        except GraphRecursionError:
            stop_reason = "max_iterations"
        except ToolLoopStopped as stopped:
            # A drawing tool was called again after it was told to stop (chunk 256). The draft
            # ends here with what was read and drawn; the call that was never run is dropped,
            # so nothing is drawn from it.
            logger.info("agent drawing_loop_stopped tool=%s", stopped.tool)
            trace.record_event("drawing_loop_stopped", stopped.tool)
            seen = without_unanswered_calls(seen)
            was_stopped_drawing = True
        answer = answer_from_draft(seen[len(messages):])
        # A model that was stopped before it wrote anything still read the data: say plainly
        # what happened, with no figure of our own; whatever the data itself draws is added later
        if was_stopped_drawing and not answer.strip():
            answer = words_beside_drawing(seen[len(messages):]) or self.STOPPED_DRAWING
        # A run that only repeated its drawing calls after offering follow-ups had finished: its
        # answer is kept (step 24; live on 16 November it repeated findings and follow-ups)
        if stop_reason == "max_iterations" and answer and is_settled_loop(seen[len(messages):]):
            logger.info("agent settled_loop kept the answer written before the repeats")
            trace.record_event("settled_loop", "kept the answer written before the repeats")
            stop_reason = "end_turn"
        # A draft that ran out of tool rounds is not trusted, even when the model wrote a sentence:
        # on 13 November it ended an "Ask why" with words about a reminder form nobody asked for
        if stop_reason == "max_iterations":
            answer = ("I could not settle on an answer within the allowed number of tool calls. "
                      "Ask a narrower question, or name the field or window you want.")
        # only this turn's own calls are evidence: a call replayed from an earlier turn in the
        # history must never vouch for this answer's figures (chunk 260)
        calls = tool_trace(seen[len(messages):])
        # The model's own words before each tool call go on the trace (chunk 221), so that why it
        # chose a tool can be read afterwards; the final answer is already the record's answer
        for message in seen[len(messages):]:
            if isinstance(message, AIMessage) and message.tool_calls:
                trace.record_step(text_of(message))
        # A presentation call the model wrote out as text (step 19) is lifted off the answer into
        # the trace, so it is validated, guarded and drawn as if it had been called
        answer, written = lift_written_calls(answer)
        answer = strip_placeholders(answer)
        # an instruction a tool result gave the model is not part of the answer (chunk 258)
        answer = strip_instruction_echoes(answer)
        if written:
            logger.info("agent written_calls lifted=%s", [c["tool"] for c in written])
            calls = calls + written
        for t in calls:
            logger.info("agent tool %s %s -> %s", t["tool"], short(t["input"]), t["result_preview"][:160])
        # The profile's post-guards, in its order: a fabricated draft (chunk 124) or a figure no
        # tool returned (chunk 125) is a problem the caller answers with one nudge.
        problem = pipeline.after(
            Draft(answer=answer, trace=tuple(calls), question=question,
                  given=(self.profile.system_prompt, tools.tool_text),
                  schema_tools=self.profile.schema_tools),
            trace)
        return {"answer": answer, "stop_reason": stop_reason, "trace": calls,
                "problem": problem.kind if problem else None,
                "fallback": problem.fallback if problem else None,
                "ungrounded": list(problem.figures) if problem else []}


#: a planned data question answered without any tool call (chunk 403)
UNTRIED = "untried"
UNTRIED_NUDGE = (
    "(Your draft answered without calling any tool. This question is about the warehouse's "
    "data and the tools to read it are offered: call the one that answers it first, then answer "
    "only from what it returns. Say you could not get the data only if a call failed.)")
#: the nudge for a metric question whose draft did not read the metric (ninth review of step M)
METRIC_NUDGE = (
    f"(Your draft did not call {METRICS_TOOL}. This question names a published metric: call "
    f"{METRICS_TOOL} for it first; the answer is written from what it returns.)")
#: the tool groups that read data; a plan holding one of them expects a data call
DATA_GROUPS = frozenset({"analytics", "logs"})


def _is_untried(request: AgentRequest, draft: dict) -> bool:
    """Whether a planned data question was answered without a single tool call.

    (a plan with analytics, the draft "I could not get that." and no call) -> True ;
    (no plan, as with routing off) -> False ; (a plan that reads no data) -> False ;
    (a metric plan whose draft only drew a card) -> True
    """
    plan = request.tool_plan
    # a metric question needs a metrics-tool read; a drawing call does not count (eighth review
    # of Gate 2 step M)
    if is_governed(plan):
        return not any(call["tool"] == METRICS_TOOL for call in draft["trace"])
    return (plan is not None and plan.command_tool is None and bool(plan.groups & DATA_GROUPS)
            and not draft["trace"] and bool(draft["answer"].strip()))

