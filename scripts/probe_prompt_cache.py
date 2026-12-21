"""Measure the prompt cache point on one model: the same question off, cold and warm.

    PYTHONPATH=. .venv/bin/python scripts/probe_prompt_cache.py \
        --model bedrock_converse:<model id> --tenant golden --plant --max-usd 1.5

Asks one question of the planted test dataset three times through the gateway: with the cache
point off, then on (cold: the first step writes the fixed front, later steps read it), then on
again at once (warm: every step reads). For each pass it prints every model call's fresh,
cache-read and cache-write input tokens and what the pass cost at the prices given, so a model
is named in AGENT_PROMPT_CACHE_MODELS only after its numbers were seen
(docs/agent-router.md). It calls a paid model: `--max-usd` is required, and the probe stops
before a pass once the spend has reached it. Planted, invented data only.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
import uuid
from dataclasses import replace

from app.agent.capabilities.registry import ToolRegistry
from app.agent.contracts import AgentRequest, ModelPrice, Principal
from app.agent.evals.overrides import run_settings_with
from app.agent.gateway import run_request, snapshot_settings
from app.agent.profiles import load_profile
from app.agent.runtime.grounded import GroundedAgent
from app.services.analytics_agent.namespaces import (
    actions_namespace,
    analytics_namespace,
    logs_namespace,
    presentation_namespace,
)
from tests.golden import plant

QUESTION = "how many units were short on 18 September 2026?"
PASSES = (("off", False), ("cold", True), ("warm", True))
WRITE_FACTOR, READ_FACTOR = 1.25, 0.1


def call_cost(call: dict, price: ModelPrice) -> float:
    """What one model call cost in USD: fresh input, cache reads and cache writes priced apart.

    >>> round(call_cost({"input_tokens": 16000, "cached_tokens": 13000, "cache_write_tokens": 0,
    ...                  "output_tokens": 400}, ModelPrice(15.0, 75.0)), 4)
    0.0945
    """
    read, written = call.get("cached_tokens") or 0, call.get("cache_write_tokens") or 0
    fresh = (call.get("input_tokens") or 0) - read - written
    per_token = price.input_per_million / 1_000_000
    return (fresh * per_token + read * per_token * READ_FACTOR + written * per_token * WRITE_FACTOR
            + (call.get("output_tokens") or 0) * price.output_per_million / 1_000_000)


async def probe(model: str, tenant: str, do_plant: bool, price: ModelPrice, max_usd: float,
                passes: tuple[str, ...] = ("off", "cold", "warm"), max_steps: int = 0) -> int:
    """Ask the question once per pass and print what each call read and wrote; 0 when every
    pass ran, 2 when the spend limit stopped it."""
    # Step 1: Plant the invented dataset when asked, so that the tool call has rows to read
    # and no real figure is ever sent to a provider.
    if do_plant:
        await plant.plant_analytics(tenant, week=True)
    registry = ToolRegistry([logs_namespace(), analytics_namespace(),
                             presentation_namespace(True), actions_namespace(True)])
    runtime = GroundedAgent(tenant, profile=load_profile("analytics"), registry=registry)
    base = run_settings_with(snapshot_settings(), model=model, routes="")
    if max_steps:
        # fewer steps bound what one pass can cost; a write and one read already prove the mark
        base = replace(base, budgets=replace(base.budgets, max_iterations=max_steps))
    spent = 0.0
    for name, is_marked in (p for p in PASSES if p[0] in passes):
        # Step 2: Look at the money before each pass, because the limit is a promise.
        if spent >= max_usd:
            print(f"stopped before '{name}': at most {spent:.3f} USD spent, limit {max_usd}")
            return 2
        settings = replace(base, model=replace(
            base.model, prompt_cache_models=(model,) if is_marked else ()))
        request = AgentRequest(
            request_id=uuid.uuid4().hex, tenant=tenant, profile="analytics", text=QUESTION,
            principal=Principal.for_service(tenant, "cache-probe"), conversation_id=None)
        result = await run_request(request, runtime=runtime, run_settings=settings)
        calls = list(result.trace.model_calls)
        cost = sum(call_cost(call, price) for call in calls)
        spent += cost
        print(f"{name:5} stop={result.stop_reason} tools={[t.tool for t in result.tool_calls]} "
              f"calls={len(calls)} at most {cost:.4f} USD")
        for n, call in enumerate(calls, 1):
            read, written = call.get("cached_tokens") or 0, call.get("cache_write_tokens") or 0
            print(f"      call {n}: ok={call.get('ok')} input={call.get('input_tokens')} "
                  f"fresh={(call.get('input_tokens') or 0) - read - written} read={read} "
                  f"written={written} output={call.get('output_tokens')} ms={call.get('ms')}")
    print(f"{model}: at most {spent:.3f} USD at the prices given")
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--model", required=True, help="the model string to measure")
    parser.add_argument("--tenant", required=True, help="the test customer code to ask about")
    parser.add_argument("--plant", action="store_true", help="plant the test dataset first")
    parser.add_argument("--max-usd", type=float, required=True, help="stop at this spend")
    parser.add_argument("--price-in", type=float, default=15.0, help="USD per million input tokens")
    parser.add_argument("--price-out", type=float, default=75.0, help="USD per million output tokens")
    parser.add_argument("--passes", default="off,cold,warm",
                        help="which passes to run; 'warm' alone reads a cache written just before")
    parser.add_argument("--max-steps", type=int, default=0,
                        help="cut each pass to this many tool rounds, to bound its cost; 0 = as configured")
    args = parser.parse_args()
    sys.exit(asyncio.run(probe(
        args.model, args.tenant, args.plant, ModelPrice(args.price_in, args.price_out),
        args.max_usd, tuple(name.strip() for name in args.passes.split(",") if name.strip()),
        args.max_steps)))
