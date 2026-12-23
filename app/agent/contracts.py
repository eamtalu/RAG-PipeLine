"""What crosses the agent's boundary: who asks, what, what the run was given, what came back.

Frozen dataclasses, no web or database types, so a channel (the Teams consumer, a web route) and
the runtime agree on one shape (docs/esmart-agent-architecture.md, section 3). Freezing is
shallow: `AgentResult.evidence_data` and `ToolCall.input` are the plain dicts the renderers
build, kept as they are so the channels' payloads do not change.
"""

from __future__ import annotations

import dataclasses
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from typing import Any, Literal, Mapping

ConversationType = Literal["personal", "group", "channel"]
#: the model tiers, weakest first; a route table and a run plan both speak in these
TIERS = ("small", "fast", "standard", "strong")
StopReason = Literal["end_turn", "max_iterations", "withheld", "declined", "timeout"]
Status = Literal["ok", "declined", "timeout"]
PrincipalKind = Literal["user", "service"]


@dataclass(frozen=True, slots=True)
class Principal:
    """The person or system behind a request, by Entra object id; roles come later."""

    tenant: str
    object_id: str
    display_name: str | None = None
    roles: tuple[str, ...] = ()
    kind: PrincipalKind = "user"

    @classmethod
    def for_service(cls, tenant: str, caller_name: str) -> Principal:
        """A system caller named by its service token, until the web has signed-in people.

        >>> Principal.for_service("acme", "web").object_id
        'service:web'
        """
        return cls(tenant=tenant, object_id=f"service:{caller_name}", kind="service")



@dataclass(frozen=True, slots=True)
class ToolPlan:
    """Which tools a run may be shown, as the orchestrator planned it (chunk 383). `groups` are
    tool namespaces; a run is bound to those the agent's profile also has, never to more.
    `command_tool` is the one tool an allowed command names: the group that owns it is cut
    down to that tool, so a command never shows the model every tool that writes."""

    groups: frozenset[str]
    command_tool: str | None = None


@dataclass(frozen=True, slots=True)
class AgentRequest:
    """One question as a channel hands it over; it never carries history, the channel does.

    `scope` is the raw feed filter dict of a logspace question (shallow-frozen like evidence);
    `tz_name` and `today` are the channel's view of the day the question is about.
    """

    request_id: str
    tenant: str
    principal: Principal
    profile: str
    text: str
    conversation_id: str | None
    conversation_type: ConversationType = "personal"
    #: The site the page looked at when asking (step 8); the action tools pre-fill it.
    site_id: str | None = None
    action: str | None = None
    deadline_seconds: float | None = None
    scope: Mapping[str, Any] | None = None
    tz_name: str | None = None
    today: date | None = None
    #: The data the asker may read (step 45), built by the channel from the person's access record.
    #: Opaque here: the tool runners hand it to app.services.scoped_data, never the model.
    data_scope: Any | None = None
    #: The access facts of this moment, for the trace only (step 45): role, all_sites, site_ids,
    #: categories, and the capability that let the run start with its outcome. Plain values.
    access: Mapping[str, Any] | None = None
    #: What started the run: ask | routine | watch | brief.
    trigger: str = "ask"
    #: What the model calls of this run are for (chunk 372); the gateway's routes are keyed by it.
    task: str = "ask.answer"
    #: The model tier the run needs: small | fast | standard | strong. None keeps today's models.
    tier: str | None = None
    #: The workflow run this run is a step of (chunk 372); None for a person's own question.
    parent_run_id: str | None = None
    #: which separate part of the conversation memory this request reads and writes (chunk
    #: 381); the Teams channel uses it to keep Test mode apart from Live. "" = the normal one
    memory_partition: str = ""
    #: the person's own message, before the channel added a scope note or a frame (chunk 381);
    #: only this may confirm that the person named something. None = `text` is the message
    asked_text: str | None = None
    #: the tools the run plan allows (chunk 383); None = every tool of the profile, as before
    tool_plan: ToolPlan | None = None
    #: what the person may do right now, in the host's permission names, read by the channel
    #: for this request (chunk 384). In a planned run a tool that needs one the person lacks is
    #: not shown to the model. None = not known: a planned run then shows no tool that needs one
    allowed_permissions: frozenset[str] | None = None
    #: the tool of the action command the rule layer allowed for this person (chunk 385);
    #: it makes the work an action whatever the classifier scores, and only that tool is shown
    command_tool: str | None = None
    #: the claimed clarification card this request continues (chunk 386): {"subject_id",
    #: "decision"}. The channel claims the card once and checks who pressed; None = a new message
    resumed_choice: Mapping[str, Any] | None = None
    #: the message answers a clarification in typed words; if it is still unclear, no second
    #: card is shown
    is_clarification_reply: bool = False
    #: The business words the classifier is shown, by kind ({"metrics": ("Fill rate", ...)}),
    #: filled by the channel from the published business dictionary (chunk 413); empty is none.
    glossary: Mapping[str, tuple[str, ...]] = field(default_factory=dict)

    def __post_init__(self) -> None:
        # An adapter bug must fail here, before any model is paid for, not as an empty question.
        for name in ("request_id", "tenant", "text"):
            if not str(getattr(self, name) or "").strip():
                raise ValueError(f"AgentRequest.{name} must not be blank")


@dataclass(frozen=True, slots=True)
class ModelSettings:
    """What building the chat model needs, snapshotted from settings before the run."""

    name: str
    ollama_base_url: str
    think: bool
    context_tokens: int
    bedrock_region: str
    max_tokens: int
    fallback_models: tuple[str, ...] = ()  # tried in order when the pinned provider fails
    gate_model: str = ""  # a cheaper model for the topic gate; empty = the pinned model
    #: the Console workspace a direct Anthropic call is billed to; a key that is not tied to
    #: one workspace is refused without it (chunk 377)
    anthropic_workspace_id: str = ""
    #: the key of the direct Claude API, from the settings (chunk 402): a process whose
    #: environment does not hold ANTHROPIC_API_KEY (the Teams consumer) still has it. Left out
    #: of every printed form of the settings.
    anthropic_api_key: str = field(default="", repr=False)
    #: the model strings whose answer calls mark the fixed front of the prompt for the
    #: provider's cache (chunk 396); empty = no call is marked
    prompt_cache_models: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class RunBudgets:
    max_iterations: int
    run_timeout_seconds: float
    call_timeout_seconds: float = 60.0  # one model call; the run deadline covers them all


@dataclass(frozen=True, slots=True)
class ResilienceSettings:
    """The numbers of a provider's guard: calls in flight, failures to open, cool-down."""

    bulkhead: int = 8
    breaker_failures: int = 3
    breaker_cooldown_seconds: float = 30.0


@dataclass(frozen=True, slots=True)
class ProviderRules:
    """Which model providers and regions may see one tenant's data; None means any (chunk 372)."""

    providers: frozenset[str] | None = None
    regions: frozenset[str] | None = None

    def allows(self, provider: str, region: str) -> bool:
        """Whether a model of this provider, served from this region, may be used.

        >>> rules = ProviderRules(providers=frozenset({"bedrock"}), regions=frozenset({"eu-west-2"}))
        >>> rules.allows("bedrock", "eu-west-2"), rules.allows("bedrock", "us-east-1")
        (True, False)
        >>> ProviderRules().allows("ollama", "local")
        True
        """
        is_provider_allowed = self.providers is None or provider in self.providers
        is_region_allowed = self.regions is None or region in self.regions
        return is_provider_allowed and is_region_allowed


@dataclass(frozen=True, slots=True)
class ModelPrice:
    """USD per million tokens; the cached input price defaults to the input price."""

    input_per_million: float
    output_per_million: float
    cached_input_per_million: float | None = None
    #: what writing input to the provider's prompt cache costs (chunk 379); None = the input price
    cache_write_per_million: float | None = None


@dataclass(frozen=True, slots=True)
class RunSettings:
    """The gateway's snapshot of every setting a run needs; the only place they are read."""

    model: ModelSettings
    budgets: RunBudgets
    public_base_url: str
    resilience: ResilienceSettings = ResilienceSettings()
    prices: Mapping[str, ModelPrice] = field(default_factory=dict)  # by model string
    #: task -> tier -> ordered model strings (chunk 372); empty keeps today's model choice
    routes: Mapping[str, Mapping[str, tuple[str, ...]]] = field(default_factory=dict)
    #: tenant ("*" = default) -> the providers and regions allowed for it; empty allows all
    provider_policy: Mapping[str, ProviderRules] = field(default_factory=dict)
    #: off | shadow (chunk 373): in shadow the classifier runs beside the answer and only records
    classifier_mode: str = "off"
    classifier_timeout_seconds: float = 3.0
    #: classifier model string -> its tuned thresholds (chunk 378); a model not listed is untuned
    classifier_thresholds: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class ExecutionContext:
    """Everything a run may know, fixed before it starts; the model never sees it."""

    request_id: str
    trace_id: str
    tenant: str
    principal: Principal
    profile: str
    conversation_id: str | None
    conversation_type: ConversationType
    started_at: datetime
    deadline_at: datetime
    model: ModelSettings
    budgets: RunBudgets
    public_base_url: str
    tz_name: str | None = None
    today: date = date.today()  # the builder always sets it; the default keeps the field optional
    resilience: ResilienceSettings = ResilienceSettings()
    task: str = "ask.answer"
    tier: str | None = None
    #: The models this run may use, in order (chunk 372). None = not routed, the model settings'
    #: own list applies; an empty tuple = routed and no model is listed for its tier or above.
    model_candidates: tuple[str, ...] | None = None
    #: The providers and regions this tenant allows; the router skips any other model.
    provider_rules: ProviderRules = ProviderRules()
    parent_run_id: str | None = None

    def seconds_left(self, now: datetime | None = None) -> float:
        """How long the run may still take, never negative.

        (deadline 120 s ahead) -> 120.0 ; (deadline passed) -> 0.0
        """
        now = now or datetime.now(timezone.utc)
        return max(0.0, (self.deadline_at - now).total_seconds())


@dataclass(frozen=True, slots=True)
class ToolCall:
    tool: str
    input: Mapping[str, Any]


@dataclass(frozen=True, slots=True)
class TraceRecord:
    """One run as stored: redacted and capped by `RunTrace.finish`, nothing else builds one."""

    trace_id: str
    request_id: str
    tenant: str
    principal_id: str
    principal_kind: str
    profile: str
    profile_version: str
    code_version: str
    model: str
    conversation_id: str | None
    conversation_type: str
    status: str  # ok | declined | timeout | error
    stop_reason: str
    declined: str | None
    started_at: datetime
    finished_at: datetime
    duration_ms: int
    iterations: int
    retries: int
    question: str
    answer: str
    guards: tuple[Mapping[str, Any], ...]
    tool_calls: tuple[Mapping[str, Any], ...]
    withheld_figures: tuple[str, ...]
    usage: Mapping[str, int] | None
    error: str | None
    # who asked, as it was then (chunk 221): a role or a site list can change after the run
    role_code: str | None = None
    scope: Mapping[str, Any] | None = None
    capability_code: str | None = None
    capability_outcome: str | None = None
    trigger: str = "ask"
    model_calls: tuple[Mapping[str, Any], ...] = ()
    steps: tuple[Mapping[str, Any], ...] = ()
    events: tuple[Mapping[str, Any], ...] = ()

    def as_row(self) -> dict[str, Any]:
        """The row a store writes: every field by name, the tuples as lists.

        (a record with two guards) -> {"trace_id": ..., "guards": [{...}, {...}], ...}
        """
        row = {f.name: getattr(self, f.name) for f in dataclasses.fields(self)}
        row["guards"] = [dict(g) for g in self.guards]
        row["tool_calls"] = [dict(t) for t in self.tool_calls]
        row["withheld_figures"] = list(self.withheld_figures)
        row["usage"] = dict(self.usage) if self.usage is not None else None
        row["scope"] = dict(self.scope) if self.scope is not None else None
        for name in ("model_calls", "steps", "events"):
            row[name] = [dict(item) for item in getattr(self, name)]
        return row


@dataclass(frozen=True, slots=True)
class AgentResult:
    """What a run produced; `to_legacy_dict` is the shape the channels have always read."""

    answer: str
    stop_reason: StopReason
    model: str
    tool_calls: tuple[ToolCall, ...] = ()
    iterations: int = 0
    retries: int = 0
    evidence: str | None = None
    evidence_data: Mapping[str, Any] | None = None
    withheld_figures: tuple[str, ...] = ()
    #: The typed blocks the presentation calls asked for (step 5), as wire-contract dicts.
    blocks: tuple[Mapping[str, Any], ...] = ()
    declined: str | None = None
    request_id: str = ""
    trace_id: str = ""
    citations: tuple = ()
    usage: Mapping[str, int] | None = None
    profile_version: str = ""  # hash of the profile file the run used
    code_version: str = ""  # short git hash of the running code
    trace: TraceRecord | None = None  # what the run did, redacted; the gateway stores it
    #: how the request ended for the usage log when the stop reason alone does not say it
    #: (chunk 385): "clarified" or "fixed_reply". None = read it from the stop reason
    outcome: str | None = None

    @property
    def status(self) -> Status:
        """Ok, declined or timeout: what a channel needs to know without the stop reason.

        >>> AgentResult(answer="", stop_reason="withheld", model="m").status
        'ok'
        """
        if self.stop_reason in ("declined", "timeout"):
            return self.stop_reason  # type: ignore[return-value]
        return "ok"

    def to_legacy_dict(self) -> dict:
        """Today's result dict, key for key, so the Teams card and the web JSON do not change.

        >>> list(AgentResult(answer="x", stop_reason="end_turn", model="m").to_legacy_dict())
        ['answer', 'stop_reason', 'tool_calls', 'iterations', 'retries', 'model', 'evidence', \
'evidence_data', 'withheld_figures', 'blocks']
        """
        out: dict[str, Any] = {
            "answer": self.answer,
            "stop_reason": self.stop_reason,
            "tool_calls": [{"tool": t.tool, "input": t.input} for t in self.tool_calls],
            "iterations": self.iterations,
            "retries": self.retries,
            "model": self.model,
            "evidence": self.evidence,
            "evidence_data": self.evidence_data,
            "withheld_figures": list(self.withheld_figures),
            "blocks": [dict(b) for b in self.blocks],
        }
        if self.declined is not None:
            out["declined"] = self.declined
        return out
