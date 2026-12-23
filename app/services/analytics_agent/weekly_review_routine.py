"""The weekly review as a routine (Gate 2 step L): the scheduler fires it, the workflow runs,
the brief is delivered at once, and each proposed task goes out as an Approve card.

The routine's `source` names the workflow and what it reads, never a question to classify:
    {"workflow": "weekly_review", "stock_metrics": ["fill_rate", "short_lines"],
     "task_tool": {"server": "tasks", "tool": "create_site_task", "title_argument": "title",
                   "site_argument": "site_id"}}
`run_weekly_review` is what the tasks runner calls instead of the agent's question (it is handed
over by the Teams consumer, so the tasks service imports nothing from the agent package). The
workflow reads only the frozen scope of the firing: one site, one company. Deliveries and
Handhelds stay parked ("not defined yet"), so in a normal week there is no fact a task could
rest on and no card. Nothing waits for an approval: the proposals are stored, the brief goes
out, and an Approve press later runs the write through the executor (`mcp_approvals.py`).

Example: Monday 07:00, Brighton, routine of Sam -> the week 15-21 Dec, Stock reads fill rate,
the brief "Stock: fill rate 95.5% ..." is in Sam's Results and the channel, no card.
"""

from __future__ import annotations

import logging
import uuid
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable, Mapping
from zoneinfo import ZoneInfo

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.mcp.approvals import PENDING, Approval
from app.agent.mcp.connection import SdkMcpConnector
from app.agent.mcp.executor import ApprovedActionExecutor
from app.agent.mcp.rows import RowApprovalStore, RowMcpCatalog
from app.agent.orchestration.orchestrator import Orchestrator, StepRunner
from app.agent.orchestration.workflow_state import RowWorkflowStore
from app.agent.workflows.weekly_review import AGENTS, WEEKLY_REVIEW, Brief, Week
from app.agent.workflows.weekly_review import WeeklyReviewRunner
from app.agent.workflows.weekly_review.actions import TaskTool, propose_tasks
from app.agent.workflows.weekly_review.workers import NoRelations
from app.services import access, scoped_data
from app.services.agent_workflows.store import PostgresWorkflowRows
from app.services.analytics_agent.weekly_review_reader import ScopedMetricReader
from app.services.mcp.host import approver_access, server_token
from app.services.mcp.rows import PostgresMcpRows
from app.services.tasks import scope as tasks_scope
from app.services.tasks.delivery import owner_refusal
from app.services.tasks import store as tasks_store
from app.services.tasks.runner import FiringPostponed, RunRefused

logger = logging.getLogger(__name__)

#: the routine source key that makes a routine a workflow routine
WORKFLOW_KEY = "workflow"
WEEKLY_REVIEW_NAME = "weekly_review"

#: Builds the step runner for one firing from the scope it may read (tests swap in theirs).
StepRunnerFactory = Callable[[scoped_data.DataScope], StepRunner]


def is_weekly_review(source: Mapping[str, Any] | None) -> bool:
    """Whether a routine's source makes it the weekly review.

    >>> is_weekly_review({"workflow": "weekly_review"}), is_weekly_review({})
    (True, False)
    """
    return (source or {}).get(WORKFLOW_KEY) == WEEKLY_REVIEW_NAME


#: the periods a review routine may cover, and what Teams calls each (owner, 23 Dec 2026): the
#: same workflow underneath, with the device-health limits applied per period
PERIOD_TITLES = {"day": "Daily review", "week": "Weekly review"}


def period_before(planned: datetime, tz: ZoneInfo, period: str) -> tuple[str, str]:
    """The days a firing reviews: yesterday for a daily review, the Monday-to-Sunday week
    before for a weekly one, in the customer's own days; ValueError for another period.

    >>> from zoneinfo import ZoneInfo
    >>> period_before(datetime(2026, 12, 28, 7, 0, tzinfo=ZoneInfo("Europe/London")),
    ...               ZoneInfo("Europe/London"), "day")
    ('2026-12-27', '2026-12-27')
    """
    if period == "week":
        return week_before(planned, tz)
    if period == "day":
        yesterday = planned.astimezone(tz).date() - timedelta(days=1)
        return yesterday.isoformat(), yesterday.isoformat()
    raise ValueError(f"a review covers a day or a week, not {period!r}")


def week_before(planned: datetime, tz: ZoneInfo) -> tuple[str, str]:
    """The full Monday-to-Sunday week before the firing, in the customer's own days.

    >>> from zoneinfo import ZoneInfo
    >>> week_before(datetime(2026, 12, 28, 7, 0, tzinfo=ZoneInfo("Europe/London")),
    ...             ZoneInfo("Europe/London"))
    ('2026-12-21', '2026-12-27')
    """
    today: date = planned.astimezone(tz).date()
    this_monday = today - timedelta(days=today.weekday())
    start = this_monday - timedelta(days=7)
    return start.isoformat(), (start + timedelta(days=6)).isoformat()


def default_step_runner(scope: scoped_data.DataScope) -> StepRunner:
    """The weekly review's own agents, reading only this firing's scope."""
    return WeeklyReviewRunner(reader_for=lambda _week: ScopedMetricReader(scope),
                              proposer=NoRelations())


class WeeklyReviewRoutine:
    """Runs the weekly review for one firing of a routine and returns what is delivered."""

    def __init__(self, session_factory: Callable[[], AsyncSession], *,
                 step_runner_for: StepRunnerFactory = default_step_runner,
                 connector: Any = None,
                 clock: Callable[[], datetime] | None = None) -> None:
        self._session_factory = session_factory
        self._step_runner_for = step_runner_for
        self._connector = connector or SdkMcpConnector(secret_for=server_token(session_factory))
        self._clock = clock

    async def __call__(self, task: Any, *, run_id: str, company: str | None,
                       site_ids: tuple[str, ...] | None, planned: datetime,
                       tz: ZoneInfo, now: datetime | None = None) -> dict[str, Any]:
        """The brief and its cards for one firing: {"answer": text, "blocks": [...]}.

        (Sam's Brighton routine, a normal week) -> the brief, no card ; (synthetic H-07 and
        route 14 facts, the task tool approved) -> the brief and one Approve card, nothing
        written ; (Sam lost Ask, Brighton or the company) -> RunRefused, nothing read ;
        (the same firing still run by another process) -> FiringPostponed
        """
        source = dict(task.source or {})
        if not is_weekly_review(source):
            raise ValueError(f"no workflow routine {source.get(WORKFLOW_KEY)!r}")
        # Step 1: Hold the review to one site of the frozen scope, and to an owner who may still
        # ask about it there, before anything is read.
        site = _one_site(task, site_ids)
        # a review always reads one concrete company, the one frozen for this firing, so its
        # figures and any later attempt's are about the same company
        if company is None or (task.company is not None and company != task.company):
            raise RunRefused("the weekly review runs only for its saved company")
        await self._check_owner(task, site, company)
        period = str(source.get("period") or "week")
        week_start, week_end = period_before(planned, tz, period)
        week = Week(customer_code=task.customer_code, site=site, start=week_start, end=week_end,
                    stock_metrics=tuple(source.get("stock_metrics") or ()), company=company)
        async with self._session_factory() as db:
            scope = await scoped_data.sites_scope(db, task.customer_code, all_sites=False,
                                                  site_ids=(site,), company=company)
        # Step 2: Run the workflow under the firing's own stable id (the routine and its planned
        # time), so an attempt after a crash resumes it: finished steps are reused and the same
        # operations are proposed, never a second set.
        workflow_run_id = firing_run_id(task.id, planned)
        result = await self._run_or_resume(task, scope, week, workflow_run_id, run_id, site,
                                           company)
        brief = result.output if isinstance(result.output, Brief) else None
        if brief is None:
            missing = ", ".join(item.step for item in result.missing) or "the review"
            return {"answer": f"The {PERIOD_TITLES[period].lower()} could not be written for "
                              f"{week_start} to {week_end} ({missing} did not finish).",
                    "blocks": []}
        # Step 3: Check the owner once more before the result is released, because the review
        # may have taken minutes and access can change meanwhile.
        await self._check_owner(task, site, company)
        # Step 4: Store the proposals before anything is delivered, so every card sent finds
        # the exact action it shows; nothing is written until its person presses Approve.
        approvals = await propose_tasks(
            brief, tool=TaskTool.from_config(source.get("task_tool")),
            proposer=self._executor(), catalog=RowMcpCatalog(PostgresMcpRows(
                self._session_factory)),
            tenant=task.customer_code, site=site, approver=task.owner_object_id,
            run_id=workflow_run_id, run_scope={"sites": [site], "company": company})
        # the brief opens with what it covers, so a daily and a weekly brief read apart
        heading = (f"{PERIOD_TITLES[period]}, {site}, {week_start}"
                   + ("" if week_end == week_start else f" to {week_end}"))
        return {"answer": f"{heading}\n{brief.text}",
                "blocks": [approval_block(a) for a in approvals if a.status == PENDING]}

    async def _run_or_resume(self, task: Any, scope: Any, week: Week, workflow_run_id: str,
                             run_id: str, site: str, company: str | None):
        """The workflow's result for this firing: a fresh run, or the stored one resumed.

        (first attempt) -> started ; (an attempt after a crash, the run's claim lapsed) ->
        resumed, finished steps reused ; (another process still renewing it) -> FiringPostponed
        """
        store = RowWorkflowStore(PostgresWorkflowRows(self._session_factory))
        orchestrator = Orchestrator(
            AGENTS, self._step_runner_for(scope), store,
            may_resume=self._owner_may_resume(task, site, company),
            **({"clock": self._clock} if self._clock else {}))
        stored = await store.load(task.customer_code, workflow_run_id)
        if stored is not None and _frozen_part(stored[0].input) != _frozen_part(week.to_record()):
            # the scope changed between attempts: nothing read under the old one is reused
            raise RunRefused("the scope of this firing changed since it started")
        if stored is None:
            try:
                return await orchestrator.start(WEEKLY_REVIEW, week,
                                                customer_code=task.customer_code,
                                                parent_run_id=run_id, run_id=workflow_run_id)
            except IntegrityError as exc:
                # a second process stored the same firing first: it runs it
                raise FiringPostponed("another process started this firing") from exc
        resumed = await orchestrator.resume(WEEKLY_REVIEW, customer_code=task.customer_code,
                                            run_id=workflow_run_id)
        if resumed is None:
            raise FiringPostponed("this firing is still being run by another process")
        return resumed

    def _executor(self) -> ApprovedActionExecutor:
        rows = PostgresMcpRows(self._session_factory)
        return ApprovedActionExecutor(
            store=RowApprovalStore(rows), catalog=RowMcpCatalog(rows),
            connector=self._connector, may_approve=approver_access(self._session_factory),
            **({"clock": self._clock} if self._clock else {}))

    async def _check_owner(self, task: Any, site: str, company: str | None) -> None:
        """Nothing when the owner may still have this review; RunRefused with the reason."""
        async with self._session_factory() as db:
            reason = await owner_refusal(db, task.customer_code, task.owner_object_id,
                                         site=site, company=company)
        if reason is not None:
            raise RunRefused(reason)

    def _owner_may_resume(self, task: Any, site: str, company: str | None):
        async def may_resume(_run) -> bool:
            async with self._session_factory() as db:
                return await owner_refusal(db, task.customer_code, task.owner_object_id,
                                           site=site, company=company) is None
        return may_resume


def _frozen_part(week_record: Mapping[str, Any]) -> tuple:
    """What a resumed firing must share with its first attempt: tenant, company, site, days.

    >>> _frozen_part({"customer_code": "c", "company": "701", "site": "BRI", "start": "a",
    ...               "end": "b", "stock_metrics": []})
    ('c', '701', 'BRI', 'a', 'b')
    """
    return tuple(week_record.get(name) for name in ("customer_code", "company", "site",
                                                    "start", "end"))


def firing_run_id(task_id: Any, planned: datetime) -> str:
    """The workflow run id of one firing: the routine and its planned time, the same on every
    attempt.

    >>> import uuid
    >>> firing_run_id(uuid.UUID(int=7), datetime(2026, 12, 28, 7, 0, tzinfo=timezone.utc))
    'routine-00000000000000000000000000000007-20261228T070000Z'
    """
    stamp = planned.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return f"routine-{uuid.UUID(str(task_id)).hex}-{stamp}"


def _one_site(task: Any, site_ids: tuple[str, ...] | None) -> str:
    """The one site the review is about: the routine's own, inside the frozen scope.

    (routine of BRI, frozen (BRI,)) -> "BRI" ; (frozen ("BRI", "LON")) -> ValueError
    """
    if task.site_id and (site_ids is None or task.site_id in site_ids):
        return task.site_id
    if site_ids and len(site_ids) == 1:
        return site_ids[0]
    raise ValueError("the weekly review is about one site; this routine reads several")


def approval_block(approval: Approval) -> dict[str, Any]:
    """The Approve card of one pending proposal: what it does and the revision it shows.

    (pending "Open a task: Check handheld H-07") -> {"type": "approval", "title": ..., ...}
    """
    return {"type": "approval", "approval_id": approval.approval_id,
            "revision": approval.revision, "title": approval.summary[:120],
            "summary": f"Nothing is done until you press Approve. Expires "
                       f"{approval.expires_at:%d %b %H:%M} UTC.",
            "approve_label": "Approve"}


async def save_weekly_review(db: AsyncSession, customer_code: str, *, owner_object_id: str,
                             owner_name: str | None, site_id: str, stock_metrics: list[str],
                             tz: ZoneInfo, now: datetime,
                             task_tool: Mapping[str, Any] | None = None, weekday: int = 0,
                             at: str = "07:00", title: str | None = None,
                             period: str = "week") -> Any:
    """Save a daily or weekly review routine with its first firing booked; ValueError for wrong
    fields. The supported way to set one up until the Routines page offers it.

    (Sam, Brighton, ["fill_rate"], Monday 07:00) -> a "Weekly review" due next Monday 07:00
    London ; (period "day") -> a "Daily review" every day at 07:00 ; (a task tool without its
    title argument, or a period other than a day or a week) -> ValueError
    """
    # Step 1: Refuse a routine that could never run as asked: a site, saved metric ids named
    # once, and a task tool named in full or not at all.
    if period not in PERIOD_TITLES:
        raise ValueError(f"a review covers a day or a week, not {period!r}")
    if not site_id:
        raise ValueError("a weekly review is about one site")
    metrics = [str(m).strip() for m in stock_metrics if str(m).strip()]
    if len(set(metrics)) != len(metrics):
        raise ValueError("a weekly review names each saved metric once")
    if task_tool is not None and TaskTool.from_config(task_tool) is None:
        raise ValueError("a task tool names its server, tool and title argument")
    owner = await access.access_record_for(db, customer_code, owner_object_id)
    if owner is None or not owner.is_active:
        raise ValueError("the owner has no active access")
    company, sites = await tasks_scope.saved_for(db, owner, customer_code, site_id)
    if company is None:
        raise ValueError("a weekly review needs the data space's one enabled company")
    source: dict[str, Any] = {WORKFLOW_KEY: WEEKLY_REVIEW_NAME, "stock_metrics": metrics,
                              "period": period}
    if task_tool is not None:
        source["task_tool"] = dict(task_tool)
    # Step 2: Store it through the routines' own store, so it is booked, rebooked, paused and
    # listed exactly like every other routine.
    return await tasks_store.create(
        db, customer_code, owner_object_id=owner_object_id, owner_name=owner_name,
        kind="schedule", title=title or PERIOD_TITLES[period],
        when={"kind": "recurring", "weekdays": list(range(7)) if period == "day" else [weekday],
              "time": at},
        tz=tz, now=now, site_id=site_id, source=source, created_via="setup",
        company=company, site_ids=sites)
