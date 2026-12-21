"""Ask the real model the golden questions and check what does not depend on its words.

    PYTHONPATH=. .venv/bin/python scripts/golden_questions.py \
        --profile analytics --tenant golden --plant

Runs every case of tests/golden/<profile>.yaml through the gateway with the configured model
(ANALYTICS_AGENT_MODEL, with the topic gate), on the named tenant's data, and checks only the
expectations the model's exact wording cannot change: how the run stopped, why it declined, which
tools it must have called, and what the answer must not contain. The last line says what the
answers cost (tokens, seconds, model calls, how many were redrafted, withheld or hit a limit). `--plant` first plants the test
dataset for the tenant (tests/golden/plant.py), which is what the nightly CI job does on its empty
database. Exit code 1 when any case misses an expectation; one line per case either way.

A release eval measures candidates without editing the environment (docs/agent-release-evals.md):
`--model bedrock_converse:<id>` asks that model alone (no fallback, no separate gate model), and
`--routes '<JSON>'` uses that route table in place of ANALYTICS_AGENT_ROUTES.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
import time
import uuid

from app.agent.capabilities.registry import ToolRegistry
from app.agent.contracts import AgentRequest, Principal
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
from app.services.logspace_agent.namespaces import logspace_namespace
from tests.golden import plant
from tests.golden.harness import Case, cost_summary, load_cases, mismatches


def _request(case: Case, tenant: str) -> AgentRequest:
    """The case as a channel would ask it: the logspace profile gets the planted day and zone."""
    extra = (
        {"tz_name": plant.LOGSPACE_TZ, "today": plant.LOGSPACE_TODAY}
        if case.profile == "logspace"
        else {}
    )
    return AgentRequest(
        request_id=uuid.uuid4().hex,
        tenant=tenant,
        principal=Principal.for_service(tenant, "golden"),
        profile=case.profile,
        text=case.question,
        conversation_id=None,
        **extra,
    )


async def main(profile: str, tenant: str, do_plant: bool, model: str = "", routes: str = "") -> int:
    # Step 1: Plant the dataset when asked, so that an empty database (the nightly job) has the
    # same rows the scripted cases run on.
    if do_plant:
        if profile == "analytics":
            await plant.plant_analytics(tenant, week=True)
            await plant.plant_delivery_story(tenant)
        else:
            await plant.plant_logspace(tenant)
    # Step 2: One registry and one runtime, composed as the channels compose them, with the real
    # model and the gate from the context.
    registry = ToolRegistry(
        [
            logs_namespace(),
            analytics_namespace(),
            logspace_namespace(),
            presentation_namespace(True),
            actions_namespace(True),
        ]
    )
    runtime = GroundedAgent(tenant, profile=load_profile(profile), registry=registry)
    # the candidate model or route table of this run, when one was named
    run_settings = run_settings_with(snapshot_settings(), model=model, routes=routes)
    if model or routes:
        print(f"{profile}: candidate model={model or '(configured)'} routes={routes or '(configured)'}")
    failed = 0
    costs: list[dict] = []
    for case in load_cases(profile):
        started = time.monotonic()
        try:
            result = await run_request(
                _request(case, tenant), runtime=runtime, prior_turns=case.history,
                run_settings=run_settings,
            )
        except Exception as exc:  # noqa: BLE001 - one broken case is a miss, never the end of the run
            failed += 1
            print(f"FAIL {profile}:{case.name} crashed: {type(exc).__name__}: {str(exc)[:200]}")
            continue
        costs.append({"stop_reason": result.stop_reason, "retries": result.retries,
                      "seconds": time.monotonic() - started, "usage": result.usage})
        missed = mismatches(case, result, scripted=False)
        called = [t.tool for t in result.tool_calls]
        kinds = [b["type"] for b in result.blocks]
        status = "ok  " if not missed else "FAIL"
        print(f"{status} {profile}:{case.name} stop={result.stop_reason} tools={called} blocks={kinds}")
        for line in missed:
            print(f"       {line}")
        if missed:
            failed += 1
            print(f"       answer: {result.answer[:300]!r}")
    total = len(load_cases(profile))
    print(f"{profile}: {failed} of {total} cases missed an expectation")
    print(f"{profile}: {total - failed} of {total} cases pass")
    # Step 3: What the answers cost, so the same run can be compared before and after a change
    # to the agent (phase A, 29 Nov 2026)
    print(f"{profile}: cost " + " ".join(f"{k}={v}" for k, v in cost_summary(costs).items()))
    return 1 if failed else 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--profile", choices=("analytics", "logspace"), required=True)
    parser.add_argument("--tenant", required=True, help="the customer code to ask about")
    parser.add_argument("--plant", action="store_true", help="plant the test dataset first")
    parser.add_argument("--model", default="", help="measure this model alone")
    parser.add_argument("--routes", default="", help="measure this route table (JSON)")
    args = parser.parse_args()
    sys.exit(asyncio.run(main(args.profile, args.tenant, args.plant, args.model, args.routes)))
