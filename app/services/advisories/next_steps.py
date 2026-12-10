"""Each kind of issue's "What to do next" list (chunk 324, owner 9 Dec 2026), per company and site.

A list lives in `issue_next_steps`: one row per step, for one company and either one site or the
whole company (site NULL). The ADVISORIES row carries every list of the company, and the edge picks
the selected site's own list, then the company's. A kind with no company list gets the default
below, so the panel is never empty.

A step's words may name the issue's own facts in curly brackets, which the page fills in for each
issue (chunk 325): "Recount {item} at {location}" reads "Recount Peach at C02A". FIELDS lists them;
a field an issue does not have is left out of the sentence, with the small word before it.

Every step names the action it would take, from ACTIONS. Today every step is drawn as a marked
placeholder on the page (owner's decision); `how` says how each action would be connected, and
docs/issue-next-steps.md is the plan. Used by the mirror and by scripts/seed_issue_next_steps.py.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Iterable, Mapping

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.persistence.models.advisory import IssueNextStep
from app.services.advisories import kinds

#: The most steps one list may hold; a panel longer than this stops being a next step.
MAX_STEPS = 8
#: A runaway guard on one company's lists: every kind, every site, MAX_STEPS each.
MAX_ROWS = 2000


#: The issue facts a step may name, as the page fills them (chunk 325).
FIELDS: dict[str, str] = {
    "item": "the item's name as the page shows it, or its number",
    "code": "the item number",
    "location": "the location code",
    "counted": "what the count found (count gaps)",
    "system": "what the system holds (count gaps)",
    "difference": "counted minus system, signed (count gaps)",
    "releases": "how many releases were short this week (items short)",
    "units_short": "how many units were short this week (items short)",
    "route": "the route in words (deliveries at risk)",
    "customer": "who the delivery goes to (deliveries at risk)",
}
_FIELD = re.compile(r"\{(\w+)\}")


def fields_in(words: str) -> set[str]:
    """The fields named in a step's words.

    >>> sorted(fields_in("Recount {item} at {location}"))
    ['item', 'location']
    >>> fields_in("Watch the location")
    set()
    """
    return set(_FIELD.findall(words or ""))


@dataclass(frozen=True)
class Action:
    """An action a step can name: its words, whether it is connected today, and how it would be."""

    label: str
    is_connected: bool
    how: str


ACTIONS: dict[str, Action] = {
    "acknowledge": Action("Acknowledge", True,
                          "exists: the advisory_act command with action acknowledge, as the Acknowledge button sends"),
    "resolve": Action("Resolve", True,
                      "exists: the advisory_act command with action resolve; needs run_actions, asks first"),
    "ask_about_issue": Action("Ask about it", True,
                              "exists: the Ask pane with {advisory_id}, so explain_advisory reads the issue first"),
    "watch_location": Action("Watch the location", True,
                             "exists: the watchlist add command for the issue's source.location"),
    "notify_team": Action("Tell the team", False,
                          "to build: post the issue to a notification group's channel through the announcer"),
    "wms_recount_task": Action("Create a recount task", False,
                               "to build: a WMS integration that creates a count task for the location"),
    "wms_replenishment_task": Action("Create a replenishment task", False,
                                     "to build: a WMS integration that creates a replenishment for the pick face"),
    "wms_stock_adjustment": Action("Adjust the stock balance", False,
                                   "to build: a WMS integration that posts an adjustment once a recount confirms it"),
    # chunk 325, from the owner's review of ChatGPT's suggestions (10 Dec 2026)
    "check_reserve_stock": Action("Check reserve stock", False,
                                  "to build: read the item's stock outside the pick face (a WMS stock read)"),
    "view_affected_picks": Action("View affected picks", False,
                                  "to build: open the item's short releases this week (pick_release rows by item)"),
    "view_orders_at_risk": Action("View orders at risk", False,
                                  "to build: needs a stock on hand against order demand feed, which does not exist"),
    "view_dispatch_blockers": Action("View dispatch blockers", False,
                                     "to build: list the route's unpicked lines and missing stock before cut-off"),
    "view_eligible_orders": Action("View eligible orders", False,
                                   "to build: needs batch use-by dates and each order's minimum shelf life"),
    "escalate_to_quality": Action("Escalate to Quality", False,
                                  "to build: post to the site's Quality group through the announcer"),
    "trace_affected_orders": Action("Trace affected orders", False,
                                    "to build: needs batch numbers on picks, to find the orders a batch went to"),
}


@dataclass(frozen=True)
class Step:
    """One default step: what to do, one line on why, and the catalogue action it would take."""

    title: str
    line: str | None
    action: str | None


#: The lists a kind shows until its company has its own; words only, no customer's names.
DEFAULTS: dict[str, tuple[Step, ...]] = {
    # chunk 325: the first step is the main one, and the words name the issue's own facts
    "count_gap": (
        Step("Recount {item} at {location}", "The system shows {system}; the count was {counted}", "wms_recount_task"),
        Step("Check the last moves at {location}", "A late putaway or a missed pick often explains a gap",
             "ask_about_issue"),
        Step("Request a stock correction only if the recount confirms the gap", None, "wms_stock_adjustment"),
    ),
    "chronic_short": (
        Step("Review the short picks of {item}",
             "Short on {releases} releases this week: the same location, or replenishment too late?",
             "view_affected_picks"),
        Step("Top up the pick face of {item}", "So the next release is not short again", "wms_replenishment_task"),
        Step("Tell purchasing {item} keeps running short", None, "notify_team"),
    ),
    "empty_location": (
        Step("Check reserve stock for {location}", "If usable stock is there, replenish {location} before the next pick",
             "check_reserve_stock"),
        Step("Recount {location} first if the system still shows stock there", None, "wms_recount_task"),
        Step("Watch {location}", "You hear when it goes empty again", "watch_location"),
    ),
    "delivery_at_risk": (
        Step("Check what is blocking {route}", "Incomplete picks, missing stock or transport", "view_dispatch_blockers"),
        Step("Give the blocker to someone before cut-off", "Tell the transport planner if the van must wait",
             "notify_team"),
        Step("Acknowledge once the plan has changed", None, "acknowledge"),
    ),
    kinds.OTHER: (
        Step("Read what the agent found", None, "ask_about_issue"),
        Step("Acknowledge it", "It stays open until it clears", "acknowledge"),
    ),
}


def _step(title: str, line: str | None, action: str | None) -> dict:
    return {"title": title, "line": line, "action": action}


def steps_payload(rows: Iterable[Any]) -> dict:
    """Every kind's company list and site lists, with the default where the company has none, and
    the action catalogue in the page's words.

    (count_gap company row + BRI row) -> {"kinds": {"count_gap": {"company": [..], "sites": {"BRI": [..]}},
    "chronic_short": {"company": <default>, "sites": {}}, ...}, "actions": {...}}
    """
    # Step 1: Group the stored steps by kind and site in their own order, so a list reads as it
    # was written whatever order the rows came back in
    lists: dict[str, dict[str | None, list]] = {}
    for row in sorted(rows, key=lambda r: (r.kind, r.site_id or "", r.position)):
        lists.setdefault(row.kind, {}).setdefault(row.site_id, []).append(_step(row.title, row.line, row.action))
    # Step 2: Every kind gets a company list, its own or the default, so the panel is never empty
    # for a kind a company has not written yet
    out = {}
    for spec in kinds.KINDS:
        mine = lists.get(spec.kind, {})
        company = mine.get(None) or [_step(s.title, s.line, s.action) for s in DEFAULTS[spec.kind]]
        out[spec.kind] = {"company": company, "sites": {site: steps for site, steps in mine.items() if site is not None}}
    return {"kinds": out,
            "actions": {key: {"label": a.label, "is_connected": a.is_connected} for key, a in ACTIONS.items()}}


async def rows_of(db: AsyncSession, customer_code: str, company: str | None) -> list[IssueNextStep]:
    """The stored steps of one company of a data space, bounded by MAX_ROWS.

    (customer, "701") -> 701's steps only ; (customer, None) -> the steps of a space with no company
    """
    mine = IssueNextStep.company.is_(None) if company is None else IssueNextStep.company == company
    result = await db.execute(select(IssueNextStep).where(IssueNextStep.customer_code == customer_code, mine)
                              .order_by(IssueNextStep.kind, IssueNextStep.site_id, IssueNextStep.position)
                              .limit(MAX_ROWS))
    return list(result.scalars())


def _checked(kind: str, steps: list[Mapping[str, Any]]) -> list[Step]:
    """The steps of a list, refused whole when a kind, an action or a title is wrong.

    ("count_gap", [{"title": "Recount", "action": "wms_recount_task"}]) -> [Step("Recount", None, ...)]
    ; ("nope", ...) -> ValueError ; (an unknown action) -> ValueError
    """
    if kind not in DEFAULTS:
        raise ValueError(f"unknown kind {kind!r}; one of {', '.join(DEFAULTS)}")
    if len(steps) > MAX_STEPS:
        raise ValueError(f"{kind}: {len(steps)} steps, at most {MAX_STEPS}")
    out = []
    for at, raw in enumerate(steps, start=1):
        title = str(raw.get("title") or "").strip()
        action = raw.get("action") or None
        line = (str(raw.get("line") or "").strip() or None)
        if not title or len(title) > 120:
            raise ValueError(f"{kind} step {at}: a title of 1 to 120 characters is needed")
        if line is not None and len(line) > 240:
            raise ValueError(f"{kind} step {at}: the line is over 240 characters")
        unknown = fields_in(f"{title} {line or ''}") - set(FIELDS)
        if unknown:
            raise ValueError(f"{kind} step {at}: unknown field {', '.join(sorted(unknown))}; one of {', '.join(FIELDS)}")
        if action is not None and action not in ACTIONS:
            raise ValueError(f"{kind} step {at}: unknown action {action!r}; one of {', '.join(ACTIONS)}")
        out.append(Step(title, line, action))
    return out


async def replace_list(db: AsyncSession, customer_code: str, company: str | None, site_id: str | None,
                       kind: str, steps: list[Mapping[str, Any]], *, actor: str) -> int:
    """Replace one list whole (an empty list removes it, so the company's or the default shows);
    the number of steps now stored. The caller commits.

    (cc, "701", "BRI", "count_gap", [two steps]) -> 2 ; (... a bad action) -> ValueError, nothing changed
    """
    # Step 1: Check every step before anything is deleted, so a bad file leaves the old list
    checked = _checked(kind, list(steps))
    # Step 2: Swap the list, so its positions always run from 0 without gaps
    same = [IssueNextStep.customer_code == customer_code, IssueNextStep.kind == kind,
            IssueNextStep.company.is_(None) if company is None else IssueNextStep.company == company,
            IssueNextStep.site_id.is_(None) if site_id is None else IssueNextStep.site_id == site_id]
    await db.execute(delete(IssueNextStep).where(*same))
    db.add_all([IssueNextStep(customer_code=customer_code, company=company, site_id=site_id, kind=kind,
                              position=at, title=s.title, line=s.line, action=s.action, updated_by=actor)
                for at, s in enumerate(checked)])
    await db.flush()
    return len(checked)
