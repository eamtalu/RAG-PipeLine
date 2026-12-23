"""The weekly review workflow: Stock, Deliveries and Handhelds in parallel, then Review (Gate 2
step J). Its agents are declared here (`AGENTS`), checked with its plan (`WEEKLY_REVIEW`), and run
by `WeeklyReviewRunner` behind the orchestrator (chunk H).

Example: Monday 07:00, Brighton, 15-21 Dec -> Stock reads fill rate and short pick lines, and
Deliveries reads deliveries on time and that went, through the governed path; Handhelds says "not
defined yet"; Review writes the brief from the checked facts.
"""

from __future__ import annotations

from typing import Any, Callable

from app.agent.orchestration.agents import AgentSpec
from app.agent.orchestration.handoff import Handoff
from app.agent.orchestration.workflow import StepPlan, WorkflowPlan
from app.agent.workflows.weekly_review import evidence, workers
from app.agent.workflows.weekly_review.contracts import (
    Brief,
    Fact,
    Relation,
    StepResult,
    Week,
)

__all__ = ["AGENTS", "WEEKLY_REVIEW", "Brief", "Fact", "Relation", "StepResult", "Week",
           "WeeklyReviewRunner", "evidence", "workers"]


def _worker(name: str, job: str) -> AgentSpec:
    return AgentSpec(name=name, job=job, profile="analytics", input_type=Week,
                     output_type=StepResult, read_groups=frozenset({"analytics"}),
                     minimum_tier="fast")


AGENTS = {spec.name: spec for spec in (
    _worker("stock", "Read the week's saved stock metrics through the governed path."),
    _worker("deliveries", "Read the week's delivery performance through the governed path."),
    _worker("handhelds", "Read the week's handheld offline figures through the governed path."),
    AgentSpec(name="review", job="Relate the sections' facts and write the brief from them.",
              profile="analytics", input_type=Handoff[StepResult], output_type=Brief,
              minimum_tier="fast"),
)}

WEEKLY_REVIEW = WorkflowPlan.of(
    "weekly_review", "2026-12-22", Week,
    (StepPlan("stock", "stock"), StepPlan("deliveries", "deliveries"),
     StepPlan("handhelds", "handhelds")),
    (StepPlan("review", "review"),),
)


class WeeklyReviewRunner:
    """Runs the weekly review's declared agents (the orchestrator's `StepRunner`)."""

    def __init__(self, *, reader_for: Callable[[Week], workers.GovernedReader],
                 proposer: workers.RelationProposer):
        self._reader_for = reader_for
        self._proposer = proposer

    async def run(self, agent: AgentSpec, given: Any, *, customer_code: str, run_id: str,
                  is_last_attempt: bool = True, progress: dict | None = None) -> Any:
        """The agent's section or brief. (stock, Week of BRI) -> StepResult ; (review,
        Handoff[StepResult]) -> Brief ; (a week of another tenant) -> raises"""
        if isinstance(given, Week) and given.customer_code != customer_code:
            raise ValueError("the week belongs to another tenant than the run")
        if agent.name == "stock":
            return await workers.stock_section(
                given, self._reader_for(given), is_last_attempt=is_last_attempt,
                progress=workers.StockProgress.from_record(progress) if progress else None)
        if agent.name == "deliveries":
            return await workers.deliveries_section(
                given, self._reader_for(given), is_last_attempt=is_last_attempt,
                progress=workers.StockProgress.from_record(progress) if progress else None)
        if agent.name == "handhelds":
            return await workers.handhelds_section(
                given, self._reader_for(given), is_last_attempt=is_last_attempt,
                progress=workers.StockProgress.from_record(progress) if progress else None)
        if agent.name in workers.PARKED:
            return await workers.undefined_section(agent.name, given, self._reader_for(given))
        if agent.name == "review":
            return await workers.review(given, self._proposer)
        raise ValueError(f"the weekly review has no agent {agent.name!r}")

    async def finalize(self, agent: AgentSpec, given: Any, *, progress: dict,
                       failure: str) -> Any:
        """The section a step leaves from its saved progress when its attempts ran out, reading
        nothing; None when the agent keeps no progress. `failure` is the approved code of the
        last attempt. (stock, 90% saved, short lines pending, "timeout") -> StepResult"""
        if agent.name in ("stock", "deliveries", "handhelds"):
            return workers.stock_from_progress(workers.StockProgress.from_record(progress),
                                               failure=failure, worker=agent.name)
        return None
