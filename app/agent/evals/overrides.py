"""The settings of an eval run: the configured ones with a candidate model or route table.

A release eval must be able to measure one model, or one whole route table, without anyone
editing the environment between runs. The override is a copy; the process settings are not
touched, so two candidates can be measured one after the other in one shell.
"""

from __future__ import annotations

from dataclasses import replace

from app.agent.contracts import RunSettings
from app.agent.gateway.routes import parse_routes


def run_settings_with(base: RunSettings, *, model: str, routes: str) -> RunSettings:
    """`base` with the named model, the named route table, both or neither.

    (model "bedrock_converse:x") -> that model alone: no fallbacks and no separate gate model,
    otherwise a failing candidate would be answered for by another model and look better ;
    (routes '{"ask.answer": {"fast": [...]}}') -> that table instead of the configured one ;
    (neither) -> `base` unchanged
    """
    settings = base
    if model:
        settings = replace(
            settings, model=replace(settings.model, name=model, fallback_models=(), gate_model="")
        )
    if routes:
        settings = replace(settings, routes=parse_routes(routes))
    return settings
