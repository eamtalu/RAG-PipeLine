"""One adapter per model provider: what it can do, and the arguments its chat model is built with.

The provider is the prefix of the model string ("ollama:qwen3:8b", "bedrock_converse:<id>",
"anthropic:<id>", "openai:<id>"). The arguments are the ones `build_model` has always passed to
LangChain's `init_chat_model`, moved here unchanged so a run on any provider is built the same
way as before; the capabilities are what the router matches a profile's needs against.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable

from app.agent.contracts import ModelSettings
from app.agent.router.cache_point import ANTHROPIC, CONVERSE

#: what the hosted providers accept today, wide enough for every profile; refined per model later
HOSTED_CONTEXT_TOKENS = 128_000


def _ollama_arguments(settings: ModelSettings) -> dict[str, Any]:
    # a small model invents less at zero temperature, and a run can be repeated
    return {
        "base_url": settings.ollama_base_url,
        "reasoning": settings.think,
        "num_ctx": settings.context_tokens,
        "temperature": 0,
    }


#: Model ids that refuse a request which sets `temperature` ("`temperature` is deprecated for
#: this model"), checked against Bedrock on 21 December 2026. A new model that refuses it fails
#: its first call with that message: add its id fragment here.
FIXED_SAMPLING_MODELS = (
    "claude-opus-4-7", "claude-opus-4-8", "claude-opus-5", "claude-sonnet-5", "claude-haiku-5",
    "claude-fable",
)


def _bedrock_arguments(settings: ModelSettings) -> dict[str, Any]:
    """What a Bedrock chat model is built with: zero temperature wherever the model takes it.

    ("bedrock_converse:qwen.qwen3-32b-v1:0") -> region, max_tokens, temperature 0 ;
    ("bedrock_converse:eu.anthropic.claude-haiku-5-5") -> region and max_tokens only
    """
    arguments = {"region_name": settings.bedrock_region, "max_tokens": settings.max_tokens}
    if not any(fragment in settings.name for fragment in FIXED_SAMPLING_MODELS):
        arguments["temperature"] = 0  # a run can be repeated, and a model invents less
    return arguments


def _no_arguments(settings: ModelSettings) -> dict[str, Any]:
    return {}


def _anthropic_arguments(settings: ModelSettings) -> dict[str, Any]:
    """What a direct Anthropic chat model is built with: the key from the settings and its
    workspace header, each when set. Without a key in the settings the client falls back to
    ANTHROPIC_API_KEY in the process environment, as before (chunk 402).

    (key "sk-ant-x", workspace "wrkspc_x") -> {"api_key": "sk-ant-x", "default_headers":
    {"anthropic-workspace-id": "wrkspc_x"}} ; (neither) -> {}
    """
    arguments: dict[str, Any] = {}
    if settings.anthropic_api_key:
        arguments["api_key"] = settings.anthropic_api_key
    if settings.anthropic_workspace_id:
        arguments["default_headers"] = {"anthropic-workspace-id": settings.anthropic_workspace_id}
    return arguments


def _local_region(settings: ModelSettings) -> str:
    return "local"


def _bedrock_region(settings: ModelSettings) -> str:
    return settings.bedrock_region


def _global_region(settings: ModelSettings) -> str:
    # the provider's own API decides where a call is served; no region is ours to choose
    return "global"


def _ollama_context(settings: ModelSettings) -> int:
    return settings.context_tokens


def _hosted_context(settings: ModelSettings) -> int:
    return HOSTED_CONTEXT_TOKENS


@dataclass(frozen=True, slots=True)
class ProviderAdapter:
    """A provider by prefix: whether it calls tools, how wide its context is, how it is built."""

    name: str
    prefixes: tuple[str, ...]
    calls_tools: bool
    _context: Callable[[ModelSettings], int]
    _arguments: Callable[[ModelSettings], dict[str, Any]]
    _region: Callable[[ModelSettings], str] = _global_region
    #: how this provider is told where the cached front of a prompt ends (cache_point.py);
    #: None = it has no prompt cache we use
    cache_style: str | None = None

    def region(self, settings: ModelSettings) -> str:
        """Where this provider serves a call from, for the tenant's region rule.

        (bedrock adapter, bedrock_region "eu-west-2") -> "eu-west-2" ; (ollama) -> "local" ;
        (anthropic) -> "global"
        """
        return self._region(settings)

    def context_tokens(self, settings: ModelSettings) -> int:
        return self._context(settings)

    def arguments(self, settings: ModelSettings) -> dict[str, Any]:
        """The keyword arguments `init_chat_model` gets for this provider.

        (ollama adapter, settings) -> {"base_url", "reasoning", "num_ctx", "temperature": 0}
        """
        return self._arguments(settings)


ADAPTERS: tuple[ProviderAdapter, ...] = (
    ProviderAdapter("ollama", ("ollama",), True, _ollama_context, _ollama_arguments, _local_region),
    ProviderAdapter(
        "bedrock", ("bedrock_converse", "bedrock"), True, _hosted_context, _bedrock_arguments,
        _bedrock_region, cache_style=CONVERSE,
    ),
    ProviderAdapter("anthropic", ("anthropic",), True, _hosted_context, _anthropic_arguments,
                    cache_style=ANTHROPIC),
    ProviderAdapter("openai", ("openai",), True, _hosted_context, _no_arguments),
)
_BY_PREFIX = {prefix: adapter for adapter in ADAPTERS for prefix in adapter.prefixes}


def adapter_for(model_name: str) -> ProviderAdapter | None:
    """The adapter of a model string's prefix, or None when no provider owns it.

    >>> adapter_for("ollama:qwen3:8b").name, adapter_for("nope:x"), adapter_for("bare")
    ('ollama', None, None)
    """
    prefix, sep, _ = model_name.partition(":")
    return _BY_PREFIX.get(prefix) if sep else None
