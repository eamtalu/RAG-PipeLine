"""The router: the candidates the settings name, filtered by what the profile needs, pinned.

`pick` walks the primary and then the fallbacks, skips a candidate no adapter knows or that cannot
serve the needs (one `agent.router.skipped` line each), pins the first that qualifies and keeps
the rest as its fallbacks. The runtime runs the pinned model and, when its provider fails
mid-run, reruns once from the start on the next fallback. The breaker, the bulkhead and the
tenant's budget are the checks later steps add here. Nothing in this module reads settings: the
candidates come from the snapshot the gateway built.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from langchain_core.language_models import BaseChatModel

from app.agent.contracts import ModelSettings, ProviderRules, ResilienceSettings
from app.agent.router.guarded import GuardedChatModel
from app.agent.router.health import ProviderHealth
from app.agent.router.policy import ModelNeeds, ModelPolicy
from app.agent.router.providers import adapter_for

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class ModelChoice:
    """What a run gets: the pinned model, the fallbacks in order, and the gate's model."""

    model: str
    fallbacks: tuple[str, ...]
    gate_model: str


class ModelRouter:
    """One per process: it owns the providers' guards (breakers, bulkheads), so every run of
    the process sees the same health."""

    def __init__(self, health: ProviderHealth | None = None):
        self.health = health or ProviderHealth()

    def pick(
        self,
        policy: ModelPolicy,
        settings: ModelSettings,
        resilience: ResilienceSettings | None = None,
        *,
        candidates: tuple[str, ...] | None = None,
        rules: ProviderRules | None = None,
    ) -> ModelChoice:
        """The choice for one run, or a ValueError naming the needs no candidate can serve.

        (needs tools+16000, primary ollama with num_ctx 16384, fallback bedrock)
        -> ModelChoice("ollama:...", ("bedrock_converse:...",), gate "ollama:...") ;
        (primary "nope:x") -> the fallback pinned, one skipped line ;
        (candidates ("a", "b") from the run's route) -> "a" pinned, "b" its fallback ;
        (rules allowing only bedrock, primary ollama, fallback bedrock) -> the fallback pinned
        """
        rules = rules or ProviderRules()
        if candidates is None:
            candidates = (settings.name, *settings.fallback_models)
        resilience = resilience or ResilienceSettings()
        # Step 1: Keep only the candidates that can serve the profile and are healthy, because
        # a model that cannot call tools, is behind an open breaker or has no slot free would
        # fail or wait at the first question, not at pick time.
        usable = [
            c for c in candidates if self._serves(c, policy.needs, settings, resilience, rules)
        ]
        if not usable:
            raise ValueError(
                f"no model can serve the profile's needs {policy.needs}; "
                f"the candidates were {list(candidates)}"
            )
        # Step 2: The gate runs on the cheap model only when the profile allows it and one is
        # configured, so a profile cannot be screened by a model its author did not accept.
        # The gate's model obeys the tenant's rules like any other, because the gate reads the
        # question too.
        wants_cheap_gate = policy.gate == "cheap" and bool(settings.gate_model)
        gate_model = (
            settings.gate_model
            if wants_cheap_gate and self._is_allowed(settings.gate_model, settings, rules)
            else usable[0]
        )
        return ModelChoice(model=usable[0], fallbacks=tuple(usable[1:]), gate_model=gate_model)

    def guarded(
        self,
        model: BaseChatModel,
        name: str,
        *,
        timeout_seconds: float,
        resilience: ResilienceSettings,
        on_call=None,
        caches_prompt: bool = False,
    ) -> GuardedChatModel:
        """The built model behind its provider's guard, for every call of the run; `on_call`
        hears each attempt (provider, model, ms, ok, usage).

        (a model named "bedrock_converse:claude", timeout 60) -> GuardedChatModel on the one
        "bedrock" guard of this process ; two runs at once -> two wrappers, the same guard, so
        a provider that fails for one run is skipped by the next ; (caches_prompt, a
        provider with a prompt cache) -> its tool-bound calls mark the fixed front
        """
        adapter = adapter_for(name)
        provider = adapter.name if adapter is not None else name.partition(":")[0]
        guard = self.health.guard_for(provider, resilience)
        return GuardedChatModel(
            inner=model,
            guard=guard,
            timeout_seconds=timeout_seconds,
            model_name=name,
            on_call=on_call,
            cache_style=adapter.cache_style if caches_prompt and adapter is not None else None,
        )

    def _serves(
        self,
        candidate: str,
        needs: ModelNeeds,
        settings: ModelSettings,
        resilience: ResilienceSettings,
        rules: ProviderRules,
    ) -> bool:
        """Whether a candidate can serve this run; a skipped one is logged with the reason.

        (a model of a provider the tenant's rules do not list) -> False, "not allowed for
        this tenant" ;
        ("ollama:qwen3:8b", needs tools and 16000 tokens, its context 16384) -> True ;
        ("nope:x") -> False, "no adapter for its prefix" ; (context 8192) -> False ;
        (its provider's breaker is open) -> False, "breaker open"
        """
        adapter = adapter_for(candidate)
        why = None
        if adapter is None:
            why = "no adapter for its prefix"
        elif not rules.allows(adapter.name, adapter.region(settings)):
            why = "not allowed for this tenant"
        elif needs.tools and not adapter.calls_tools:
            why = "it cannot call tools"
        elif adapter.context_tokens(settings) < needs.context_tokens:
            why = (
                f"its context of {adapter.context_tokens(settings)} tokens is below the "
                f"{needs.context_tokens} the profile needs"
            )
        else:
            why = self.health.guard_for(adapter.name, resilience).availability()
        if why is not None:
            logger.warning("agent.router.skipped model=%s why=%s", candidate, why)
            return False
        return True

    @staticmethod
    def _is_allowed(candidate: str, settings: ModelSettings, rules: ProviderRules) -> bool:
        """Whether the tenant's rules allow this model's provider and region.

        ("ollama:cheap", rules allowing only bedrock) -> False ; ("nope:x") -> False
        """
        adapter = adapter_for(candidate)
        return adapter is not None and rules.allows(adapter.name, adapter.region(settings))
