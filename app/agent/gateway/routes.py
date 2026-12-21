"""Routes: which models may serve a task at a tier, as data the operator supplies.

`ANALYTICS_AGENT_ROUTES` is a JSON object of task -> tier -> ordered model strings, for example
`{"ask.answer": {"fast": ["bedrock_converse:a"], "strong": ["bedrock_converse:b"]}}`.
An empty setting keeps today's model choice exactly. Nothing here calls a model or reads a
setting: `parse_routes` turns the setting's text into the table the gateway snapshots, and
`candidates_for` reads that table for one run.
"""

from __future__ import annotations

import json
from typing import Mapping

# The tier names (weakest first; a run may move up the list when its tier has no model, never
# down) live with the shared contracts, so the orchestrator can use them without importing the
# gateway: the gateway imports the orchestrator, never the other way round.
from app.agent.contracts import TIERS

SETTING = "ANALYTICS_AGENT_ROUTES"

RouteTable = Mapping[str, Mapping[str, tuple[str, ...]]]


def parse_routes(raw: str) -> dict[str, dict[str, tuple[str, ...]]]:
    """The route table of the setting's JSON, refused with the setting's name when malformed.

    >>> parse_routes('{"ask.answer": {"fast": ["ollama:a", "ollama:b"]}}')
    {'ask.answer': {'fast': ('ollama:a', 'ollama:b')}}
    >>> parse_routes("")
    {}
    """
    if not raw.strip():
        return {}
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"{SETTING} is not valid JSON: {exc}") from None
    if not isinstance(data, dict):
        raise ValueError(f"{SETTING} must be a JSON object of task to tiers")
    return {str(task): _tiers_of(task, tiers) for task, tiers in data.items()}


def _tiers_of(task: str, tiers: object) -> dict[str, tuple[str, ...]]:
    """One task's tiers, each an ordered tuple of model strings.

    >>> _tiers_of("ask.answer", {"strong": ["ollama:big"]})
    {'strong': ('ollama:big',)}
    """
    if not isinstance(tiers, dict):
        raise ValueError(f"{SETTING}: {task!r} must map a tier to a list of models")
    out: dict[str, tuple[str, ...]] = {}
    for tier, models in tiers.items():
        if tier not in TIERS:
            raise ValueError(f"{SETTING}: {task!r} has unknown tier {tier!r}; tiers are {list(TIERS)}")
        is_model_list = isinstance(models, list) and all(
            isinstance(m, str) and m.strip() for m in models
        )
        if not is_model_list:
            raise ValueError(f"{SETTING}: {task!r} tier {tier!r} must be a list of model strings")
        out[tier] = tuple(m.strip() for m in models)
    return out


def candidates_for(
    routes: RouteTable, task: str, tier: str | None, *, default: tuple[str, ...]
) -> tuple[str, ...]:
    """The models one run may use, in order: its tier's, then each stronger tier's.

    >>> routes = {"ask.answer": {"fast": ("a",), "strong": ("b", "a")}}
    >>> candidates_for(routes, "ask.answer", "fast", default=("today",))
    ('a', 'b')
    >>> candidates_for(routes, "ask.answer", None, default=("today",))
    ('today',)
    >>> candidates_for({}, "ask.answer", "fast", default=("today",))
    ('today',)
    """
    if tier is not None and tier not in TIERS:
        raise ValueError(f"unknown tier {tier!r}; tiers are {list(TIERS)}")
    # Step 1: Without a tier or without a route for this task the run keeps today's models,
    # so that an empty setting or a task nobody routed yet changes nothing.
    if tier is None or task not in routes:
        return default
    # Step 2: Walk from the run's tier upward only, because a weaker model than the one the
    # question needs would trade accuracy for availability without anyone deciding that.
    by_tier = routes[task]
    ordered: list[str] = []
    for name in TIERS[TIERS.index(tier):]:
        ordered.extend(m for m in by_tier.get(name, ()) if m not in ordered)
    return tuple(ordered)
