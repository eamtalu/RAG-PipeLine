"""The check registry (chunk 302, eSmart Eye v2 phase 3): what eSmart Eye looks at all day.

A check is a plain-word name for something the app already watches: an advisory kind an agent
produces, a figure with a configured target, or the freshness of the data. The list is written
once, here; nothing is stored for it. Each check's status is worked out from a site's facts by
one rule, and a check whose source does not exist is "not set up" with the agent's own reason.
Used by site_checks.py, which gathers the facts and mirrors the row the Health check page reads.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Callable

from app.services.advisories import registry as agents

FAILING, WATCH, PASSING, NO_DATA, NOT_SET_UP = "failing", "watch", "passing", "no_data", "not_set_up"
#: The statuses of a check that was judged: the only ones the pass rate counts.
JUDGED = (FAILING, WATCH, PASSING)
#: The words of an agent's check whose agent has not looked lately (step 90).
NOT_LOOKED = "Not checked lately"
#: The words of a check whose last read was cut off or failed, so nothing it says is known (chunk 341).
NOT_FINISHED = "The last read did not finish"
#: The most issues one check carries to the page; the count is always the whole number.
MAX_LISTED = 10


@dataclass(frozen=True)
class IssueFact:
    """One live advisory of the site, as much as a check needs of it."""

    id: str
    kind: str
    severity: str
    status: str
    title: str
    snoozed_until: datetime | None


@dataclass(frozen=True)
class Facts:
    """What one site (or all sites) has to be judged on, gathered once for every check."""

    issues: tuple[IssueFact, ...]
    #: Whether any stock count was taken in the last 24 hours.
    has_counts: bool
    lines_today: int
    lines_week: int
    deliveries_today: int
    fill_rate: float | None
    fill_target: float
    #: Of the handheld calls of the last 24 hours, the share still arriving (not sealed), and above
    #: which the figures can still move.
    unsealed_share: float | None
    calls_last_day: int
    share_limit: float
    #: The agents that looked at this space lately (step 90); None when not known, as in old callers.
    agents_ran: frozenset[str] | None = None
    #: The issue kinds whose last read was cut off or failed (chunk 341): such a check never passes.
    incomplete_kinds: frozenset[str] = frozenset()


def _plural(n: int, one: str, many: str) -> str:
    """The count with its noun.

    >>> _plural(1, "location doesn't match", "locations don't match"), _plural(3, "item", "items")
    ("1 location doesn't match", '3 items')
    """
    return f"{n} {one if n == 1 else many}"


def _per_hundred(rate: float) -> str:
    """A rate as "so many in 100", with one decimal only when it has one.

    >>> _per_hundred(0.991), _per_hundred(0.98), _per_hundred(1.0)
    ('99.1', '98', '100')
    """
    return f"{rate * 100:.1f}".rstrip("0").rstrip(".")


@dataclass(frozen=True)
class Check:
    """One check: where it belongs, what it is called, what it looks at, and how it is judged."""

    id: str
    area: str
    name: str
    #: One paragraph in plain words: what it checks and when it fails.
    what: str
    #: The advisory kind whose issues are this check's findings; None for a figure.
    kind: str | None = None
    #: The agent that looks, for "last checked" and how often it runs; None for a figure.
    agent: str | None = None
    #: Whether the site has anything for this check to judge.
    has_data: Callable[[Facts], bool] = lambda facts: False
    #: The words when issues are open (given their number) and when none is.
    found: Callable[[int], str] = lambda n: _plural(n, "issue", "issues")
    clear: Callable[[Facts], str] = lambda facts: "Nothing found"
    empty: str = "No data today"
    #: A figure outside its target makes the check "keep an eye": the words then, or None.
    off_target: Callable[[Facts], str | None] = lambda facts: None
    #: Why it is not set up, in the off agent's own words; None for a check that runs.
    off_reason: str | None = None


def _fill_words(facts: Facts) -> str:
    return f"{_per_hundred(facts.fill_rate or 0)} in 100 · aim is {_per_hundred(facts.fill_target)}"


def _arriving_words(facts: Facts) -> str | None:
    share = facts.unsealed_share
    if share is None or share <= facts.share_limit:
        return None
    return f"{round(share * 100)}% of calls still arriving"


CHECKS: tuple[Check, ...] = (
    Check(
        id="counts_match", area="Stock", name="Counts match the system", kind="count_gap", agent="stock",
        what="Compares every stock count taken in the last 24 hours with what the system expects in that "
             "location. It fails when a location was counted empty or a gap is large for its unit: 2 cases, "
             "12 each or 10 kg by default, and at least 2% of what the system expects.",
        has_data=lambda f: f.has_counts,
        found=lambda n: _plural(n, "location doesn't match", "locations don't match"),
        clear=lambda f: "All counts match", empty="No counts in the last 24 hours"),
    Check(
        id="locations_have_stock", area="Stock", name="Pick locations have stock", kind="empty_location",
        agent="location",
        what="Counts how often a picker found a location empty today. It fails when the same location "
             "was found empty six times or more.",
        has_data=lambda f: f.lines_today > 0,
        found=lambda n: _plural(n, "location keeps running empty", "locations keep running empty"),
        clear=lambda f: "None keeps running empty", empty="Nothing picked today"),
    Check(
        id="about_to_run_out", area="Stock", name="Nothing is about to run out",
        what="Would warn before an item runs out, from what is due in from suppliers.",
        off_reason=agents.spec("shortage").off_reason),
    Check(
        id="picked_in_full", area="Picking", name="Lines are picked in full",
        what="Today's lines picked in full, out of every 100 lines, against the aim set for the "
             "operation. Below the aim it is one to keep an eye on.",
        has_data=lambda f: f.lines_today > 0 and f.fill_rate is not None,
        clear=_fill_words, empty="Nothing picked today",
        off_target=lambda f: _fill_words(f) if f.fill_rate is not None and f.fill_rate < f.fill_target else None),
    Check(
        id="short_again", area="Picking", name="No item is short again and again", kind="chronic_short",
        agent="stock",
        what="Looks for an item that was short on five or more releases in the last seven days. "
             "It fails when one is high: short on ten releases or more.",
        has_data=lambda f: f.lines_week > 0,
        found=lambda n: _plural(n, "item short again this week", "items short again this week"),
        clear=lambda f: "None this week", empty="Nothing picked this week"),
    Check(
        id="enough_pickers", area="Picking", name="Enough pickers on shift",
        what="Would compare the lines expected with the pickers rostered for each shift.",
        off_reason=agents.spec("forecast").off_reason),
    Check(
        id="leave_complete", area="Deliveries", name="Deliveries will leave complete", kind="delivery_at_risk",
        agent="delivery",
        what="Follows every delivery due out today against the time its route usually leaves. It fails "
             "when a delivery is likely to leave lines behind.",
        has_data=lambda f: f.deliveries_today > 0,
        found=lambda n: _plural(n, "delivery at risk", "deliveries at risk"),
        clear=lambda f: f"All {f.deliveries_today} on course" if f.deliveries_today else "All on course",
        empty="No deliveries today"),
    Check(
        id="data_arriving", area="Planning", name="Data is arriving",
        what="Watches the handheld calls of the last 24 hours: how many have arrived in full and been "
             "settled. While more than a fifth are still arriving, the figures can move, so it is one to "
             "keep an eye on.",
        has_data=lambda f: f.calls_last_day > 0,
        clear=lambda f: "Up to date", empty="No data yet", off_target=_arriving_words),
)

BY_ID = {check.id: check for check in CHECKS}


def judge(check: Check, facts: Facts) -> dict:
    """One check's status and words for a site's facts.

    (counts_match, one open HIGH count gap) -> failing, "1 location doesn't match" ;
    (only a snoozed issue) -> watch, "1 snoozed" ; (no counts taken, no issue) -> no_data ;
    (short_again, release read failed, no issue) -> no_data, "The last read did not finish" ;
    (a check with an off reason) -> not_set_up
    """
    head = {"id": check.id, "area": check.area, "name": check.name, "what": check.what, "kind": check.kind,
            "issues": [], "snoozed": [], "issue_count": 0, "snoozed_count": 0}
    # Step 1: A check with no source says so, otherwise it would read as healthy for ever
    if check.off_reason:
        return {**head, "status": NOT_SET_UP, "result": "Not set up", "reason": check.off_reason}
    mine = [i for i in facts.issues if check.kind and i.kind == check.kind]
    live = [i for i in mine if i.status != "snoozed"]
    snoozed = [i for i in mine if i.status == "snoozed"]
    listed = {"issues": [_listed(i) for i in live[:MAX_LISTED]], "snoozed": [_listed(i) for i in snoozed[:MAX_LISTED]],
              "issue_count": len(live), "snoozed_count": len(snoozed)}
    # Step 2: An issue that is not resolved decides, acknowledged or not, because acknowledging
    # says "seen", not "fixed"
    if any(i.severity == "high" for i in live):
        return {**head, **listed, "status": FAILING, "result": check.found(sum(i.severity == "high" for i in live))}
    if live:
        return {**head, **listed, "status": WATCH, "result": check.found(len(live))}
    outside = check.off_target(facts)
    if outside:
        return {**head, **listed, "status": WATCH, "result": outside}
    # Step 3: A snoozed issue does not fail the check, and does not let it pass either, otherwise
    # snoozing would make a check look healthy
    if snoozed:
        return {**head, **listed, "status": WATCH, "result": f"{len(snoozed)} snoozed"}
    # Step 4: With nothing to judge the check says so; "passing" is only for something looked at,
    # and an agent's check only when the agent looked lately (step 90: test data no agent reads,
    # or an agent switched off, must never read "All counts match")
    if check.agent and facts.agents_ran is not None and check.agent not in facts.agents_ran:
        return {**head, **listed, "status": NO_DATA, "result": NOT_LOOKED}
    # Step 5: A read that did not finish proves nothing, otherwise a failed release read would read
    # "None this week" (chunk 341); an open issue above still decides first
    if check.kind and check.kind in facts.incomplete_kinds:
        return {**head, **listed, "status": NO_DATA, "result": NOT_FINISHED}
    # Step 6: Only a check that was read whole and has something to judge may pass
    if not check.has_data(facts):
        return {**head, **listed, "status": NO_DATA, "result": check.empty}
    return {**head, **listed, "status": PASSING, "result": check.clear(facts)}


def _listed(issue: IssueFact) -> dict:
    return {"id": issue.id, "title": issue.title, "severity": issue.severity, "status": issue.status,
            "snoozed_until": issue.snoozed_until.isoformat() if issue.snoozed_until else None}


def judge_all(facts: Facts) -> list[dict]:
    """Every check for a site's facts, in the registry's order."""
    return [judge(check, facts) for check in CHECKS]


def counts_of(checks: list[dict]) -> dict:
    """How many checks have each status, how many were judged, and how many there are.

    >>> counts_of([{"status": "passing"}, {"status": "failing"}, {"status": "not_set_up"}, {"status": "no_data"}])
    {'failing': 1, 'watch': 0, 'passing': 1, 'no_data': 1, 'not_set_up': 1, 'judged': 2, 'total': 4}
    """
    counts = {status: sum(c["status"] == status for c in checks)
              for status in (FAILING, WATCH, PASSING, NO_DATA, NOT_SET_UP)}
    return {**counts, "judged": sum(counts[status] for status in JUDGED), "total": len(checks)}
