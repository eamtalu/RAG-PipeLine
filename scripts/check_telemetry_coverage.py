"""Check that a period's telemetry is complete, before routing is switched on.

    PYTHONPATH=. venv/bin/python scripts/check_telemetry_coverage.py <customer> --days 3

Read-only. For the customer and the window it compares three things by id: the Teams questions
that were answered, the usage events, and the run traces. It passes when every request has a
usage event with a known outcome and every run that called the classifier has its scores, or a
recorded classifier failure, on its trace (docs/agent-release-evals.md, "Before routing is
switched on"). It reads ids, outcomes, model-call purposes and event kinds: no question and no
answer is selected, so it may be run on any server. Exit code 0 when complete, 1 when not,
2 when the window holds more rows than `--limit` and must be narrowed.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from datetime import datetime, timedelta, timezone

from sqlalchemy import select

from app.config.database import async_session
from app.persistence.models.agent_trace import AgentTrace
from app.persistence.models.agent_usage_event import AgentUsageEvent
from app.persistence.models.teams_conversation_turn import TeamsConversationTurn
from app.services.agent_usage.coverage import MAX_NAMED, coverage

LIMIT = 50_000


async def read_window(customer: str, since: datetime, limit: int) -> dict | None:
    """The ids of the window: answered Teams jobs, usage events, traces; None when any of the
    three holds more than `limit` rows, because a cut-off read would report false gaps.

    ("tmp-test", three days ago, 50000) -> {"request_ids": [...], "usage": [...], "traces": [...]}
    """
    async with async_session() as db:
        turns = (await db.execute(
            select(TeamsConversationTurn.job_id).where(
                TeamsConversationTurn.customer_code == customer,
                TeamsConversationTurn.role == "assistant",
                TeamsConversationTurn.job_id.is_not(None),
                TeamsConversationTurn.created_at >= since).limit(limit + 1))).all()
        usage = (await db.execute(
            select(AgentUsageEvent.request_id, AgentUsageEvent.run_id, AgentUsageEvent.outcome)
            .where(AgentUsageEvent.customer_code == customer,
                   AgentUsageEvent.started_at >= since).limit(limit + 1))).all()
        traces = (await db.execute(
            select(AgentTrace.trace_id, AgentTrace.request_id, AgentTrace.model_calls,
                   AgentTrace.events)
            .where(AgentTrace.customer_code == customer,
                   AgentTrace.started_at >= since).limit(limit + 1))).all()
    if max(len(turns), len(usage), len(traces)) > limit:
        return None
    return {
        "request_ids": [row.job_id for row in turns],
        "usage": [dict(row._mapping) for row in usage],
        # only what the check needs of a call and an event: never a detail's text beyond JSON keys
        "traces": [dict(row._mapping) for row in traces],
    }


def report(found: dict) -> list[str]:
    """The result as lines to print.

    >>> report({"is_complete": True, "requests": 3, "requests_with_usage": 3, "runs": 3,
    ...         "retried_requests": 0, "by_outcome": {"answered": 3}, "classifier_runs": 2,
    ...         "classifier_runs_with_scores": 2, "classifier_failures": 0, "missing_usage": [],
    ...         "bad_outcome": [], "missing_scores": []})[-1]
    'COMPLETE'
    """
    lines = [
        f"requests: {found['requests']}, with a usage event: {found['requests_with_usage']}",
        f"runs: {found['runs']}, requests tried more than once: {found['retried_requests']}",
        "outcomes: " + (", ".join(f"{k} {v}" for k, v in found["by_outcome"].items()) or "none"),
        f"classifier runs: {found['classifier_runs']}, with scores: "
        f"{found['classifier_runs_with_scores']}, recorded failures: {found['classifier_failures']}",
    ]
    for key, title in (("missing_usage", "requests with no usage event"),
                       ("bad_outcome", "runs with no known outcome"),
                       ("missing_scores", "classifier traces with no decision")):
        if found[key]:
            shown = ", ".join(found[key][:MAX_NAMED])
            more = f" and {len(found[key]) - MAX_NAMED} more" if len(found[key]) > MAX_NAMED else ""
            lines.append(f"{title}: {len(found[key])}: {shown}{more}")
    if not found["requests"]:
        lines.append("nothing was asked in this window, so nothing is proven")
    lines.append("COMPLETE" if found["is_complete"] else "NOT COMPLETE")
    return lines


async def main(customer: str, days: float, limit: int) -> int:
    since = datetime.now(timezone.utc) - timedelta(days=days)
    window = await read_window(customer, since, limit)
    if window is None:
        print(f"more than {limit} rows in the window; narrow it with --days", file=sys.stderr)
        return 2
    found = coverage(**window)
    print(f"{customer}, last {days:g} days")
    print("\n".join(report(found)))
    return 0 if found["is_complete"] else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("customer")
    parser.add_argument("--days", type=float, default=3.0)
    parser.add_argument("--limit", type=int, default=LIMIT)
    args = parser.parse_args()
    sys.exit(asyncio.run(main(args.customer, args.days, args.limit)))
