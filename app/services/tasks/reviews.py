"""The published reviews a person schedules for themselves (chunk 424): a Daily review and a
Weekly review, each with the fixed sections Stock, Deliveries and Handhelds (owner, 23 Dec 2026).

What a review reads is the product's, never the person's: they pick one of the two, a site they
can access, the time and, for a Weekly review, the weekday. The routine is saved through the
routines' own store, so it is booked, rebooked, paused, stopped and listed like any routine, and
the scheduler hands its firing to the review workflow. This module names the workflow by its key
only and imports nothing from the agent package, so the routines service stays apart from it.
Used by `commands.py` (the `review_create` command), `templates.py` (the row the edge reads them from) and
`analytics_agent/weekly_review_routine.save_weekly_review` (the server-side setup).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Mapping, Sequence
from zoneinfo import ZoneInfo

from sqlalchemy.ext.asyncio import AsyncSession

from app.services.tasks import store

#: the routine source key that makes a routine a workflow routine, and the review's workflow
WORKFLOW_KEY = "workflow"
WORKFLOW = "weekly_review"
#: the sections every review has, in the order a person reads them
SECTIONS = ("Stock", "Deliveries", "Handhelds")
#: what the Stock section reads: the published fill-rate figures (docs/weekly-review.md)
STOCK_METRICS = ("fill_rate", "short_lines")
#: the one task tool a review may propose a "Check H07" task through; a tenant that has not
#: approved it as a write gets the brief and no card
TASK_TOOL = {"server": "tasks", "tool": "create_site_task", "title_argument": "title",
             "site_argument": "site_id"}
#: how a routine made with New review in Teams says where it came from
VIA_NEW_REVIEW = "new_review"
_TIME = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


@dataclass(frozen=True)
class Review:
    """One published review: the period it covers and the title its routine carries."""

    period: str
    title: str

    @property
    def has_weekday(self) -> bool:
        return self.period == "week"


PUBLISHED = (Review("day", "Daily review"), Review("week", "Weekly review"))
_BY_PERIOD = {r.period: r for r in PUBLISHED}


def catalog() -> list[dict[str, Any]]:
    """The published reviews as Teams offers them under New review.

    >>> [(r["title"], r["has_weekday"]) for r in catalog()]
    [('Daily review', False), ('Weekly review', True)]
    """
    return [{"period": r.period, "title": r.title, "sections": list(SECTIONS),
             "has_weekday": r.has_weekday} for r in PUBLISHED]


def title_of(period: str) -> str:
    """The title of the review of a period; ValueError for any other period.

    >>> title_of("day")
    'Daily review'
    """
    review = _BY_PERIOD.get(period)
    if review is None:
        raise ValueError("pick the Daily review or the Weekly review")
    return review.title


def when_of(period: str, at: Any, weekday: Any = None) -> dict[str, Any]:
    """The clock of a review as the person picked it; ValueError for one that could not run.

    >>> when_of("day", "06:30")
    {'kind': 'recurring', 'weekdays': [0, 1, 2, 3, 4, 5, 6], 'time': '06:30'}
    >>> when_of("week", "16:00", 4)
    {'kind': 'recurring', 'weekdays': [4], 'time': '16:00'}
    """
    # Step 1: Only a published period, otherwise the review would read a span it has no words for
    title_of(period)
    # Step 2: A time of day, otherwise the scheduler has nothing to book
    if not isinstance(at, str) or not _TIME.match(at):
        raise ValueError("a review needs a time of day, such as 07:00")
    # Step 3: A Daily review runs every day; a Weekly review on exactly one weekday, Monday 0,
    # otherwise a week would be read twice or a day skipped
    if period == "day":
        if weekday is not None:
            raise ValueError("a Daily review runs every day, so it takes no weekday")
        return {"kind": "recurring", "weekdays": list(range(7)), "time": at}
    if isinstance(weekday, bool) or not isinstance(weekday, int) or not 0 <= weekday <= 6:
        raise ValueError("a Weekly review needs a weekday, Monday to Sunday")
    return {"kind": "recurring", "weekdays": [weekday], "time": at}


def source_of(period: str, *, stock_metrics: Sequence[str] = STOCK_METRICS,
              task_tool: Mapping[str, Any] | None = TASK_TOOL) -> dict[str, Any]:
    """What a review routine reads, which the scheduler hands to the review workflow.

    >>> source_of("day", stock_metrics=["fill_rate"], task_tool=None)
    {'workflow': 'weekly_review', 'period': 'day', 'stock_metrics': ['fill_rate']}
    """
    source: dict[str, Any] = {WORKFLOW_KEY: WORKFLOW, "period": period,
                              "stock_metrics": list(stock_metrics)}
    if task_tool is not None:
        source["task_tool"] = dict(task_tool)
    return source


async def create(db: AsyncSession, customer_code: str, *, owner_object_id: str,
                 owner_name: str | None, period: str, site_id: str, at: Any, weekday: Any,
                 tz: ZoneInfo, now: datetime, company: str | None, site_ids: list[str],
                 created_via: str = VIA_NEW_REVIEW,
                 stock_metrics: Sequence[str] = STOCK_METRICS,
                 task_tool: Mapping[str, Any] | None = TASK_TOOL,
                 title: str | None = None) -> Any:
    """Save a review routine about one site with its first firing booked; ValueError for one
    that could not run as picked.

    (Sam, "week", BRI, "16:00", Friday 4) -> "Weekly review" due Fri 16:00 London ;
    ("day", BRI, "06:30") -> "Daily review" every day ; (no company in use) -> ValueError
    """
    # Step 1: Refuse a review with no site or no company, because a firing reads one company at
    # one site and would otherwise be refused at every run
    if not site_id:
        raise ValueError("a review is about one site")
    if company is None:
        raise ValueError("a review needs the data space's one enabled company")
    when = when_of(period, at, weekday)
    # Step 2: Save it through the routines' own store, so it is booked and listed like any routine
    return await store.create(
        db, customer_code, owner_object_id=owner_object_id, owner_name=owner_name,
        kind="schedule", title=title or title_of(period), when=when, tz=tz, now=now,
        site_id=site_id, source=source_of(period, stock_metrics=stock_metrics,
                                          task_tool=task_tool),
        created_via=created_via, company=company, site_ids=site_ids)
