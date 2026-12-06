"""A dry run of check triggers replacing a legacy group, from plain rows; nothing is sent or written.

Owner, 6 Dec 2026: before StockController is switched off, preview the last five days without sending:
what the replacement triggers would actually post after the hourly cap, compared issue by issue and
channel by channel with what the group did, including the Medium-only repeated shorts, and proof that
the two triggers together never exceed the group's five cards an hour. It also counts, per channel and
minute, the web app alerts and the trigger cards together, to show the web alerts keep their room.
Pure functions only (standard library), so the script can run on the server before any migration.
Used by scripts/preview_trigger_replacement.py; `matches` agrees with app/services/triggers/firing.py.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime

#: The issue kind each issue-based check finds (checks/registry.py).
KIND_OF_CHECK = {"counts_match": "count_gap", "locations_have_stock": "empty_location",
                 "short_again": "chronic_short", "leave_complete": "delivery_at_risk"}
CAP_PER_HOUR = 5
#: A channel's sends a minute, and the half app cards may use (dispatcher.Budget).
CHANNEL_PER_MINUTE = 20


@dataclass(frozen=True)
class Issue:
    id: str
    kind: str
    severity: str
    company: str | None
    site_id: str | None
    title: str
    notified_at: datetime
    #: When it opened: the runner announces a tick's new issues oldest first (`store.unnotified`).
    opened_at: datetime | None = None


@dataclass(frozen=True)
class TriggerSpec:
    check_id: str
    min_severity: str          # high | medium
    days: str = "any"
    all_sites: bool = True
    site_ids: tuple[str, ...] = ()
    company: str | None = None


@dataclass
class Outcome:
    """What one issue would do under the triggers: sent, held, or nothing."""

    issue: Issue
    by: list[str] = field(default_factory=list)
    post: str = "none"         # sent | held | already (the channel had its card before) | none


def matches(spec: TriggerSpec, issue: Issue, *, local_weekday: int) -> bool:
    """Whether a trigger takes an issue; the same rule as firing.matches.

    >>> i = Issue("1", "chronic_short", "medium", "915", "BRI", "Ginger", datetime(2026, 12, 7))
    >>> matches(TriggerSpec("short_again", "medium", company="915"), i, local_weekday=0)
    True
    >>> matches(TriggerSpec("short_again", "high", company="915"), i, local_weekday=0)
    False
    """
    if KIND_OF_CHECK.get(spec.check_id) != issue.kind or spec.company != issue.company:
        return False
    if not (issue.severity == "high" or (spec.min_severity == "medium" and issue.severity == "medium")):
        return False
    if spec.days == "weekdays" and local_weekday >= 5:
        return False
    return spec.all_sites or (issue.site_id is not None and issue.site_id in spec.site_ids)


def simulate(issues: list[Issue], specs: list[TriggerSpec], *, weekday_of,
             already: frozenset[str] | set[str] = frozenset()) -> list[Outcome]:
    """Every issue under one owner's triggers on one channel, with their shared cap of five an hour.

    Issues are taken in the order they were announced; an issue two triggers take is one card; an issue
    whose card the channel already had is skipped as "already" and uses no slot, as firing does.
    """
    outcomes: list[Outcome] = []
    sent_per_hour: Counter = Counter()
    for issue in sorted(issues, key=lambda i: (i.notified_at, i.opened_at or i.notified_at, i.id)):
        outcome = Outcome(issue, by=[s.check_id for s in specs if matches(s, issue, local_weekday=weekday_of(issue))])
        if outcome.by and issue.id in already:
            outcome.post = "already"
        elif outcome.by:
            hour = issue.notified_at.replace(minute=0, second=0, microsecond=0)
            if sent_per_hour[hour] < CAP_PER_HOUR:
                sent_per_hour[hour] += 1
                outcome.post = "sent"
            else:
                outcome.post = "held"
        outcomes.append(outcome)
    return outcomes


def max_sent_in_an_hour(outcomes: list[Outcome]) -> int:
    """The most cards the triggers would send in any one clock hour; never above the cap."""
    per_hour = Counter(o.issue.notified_at.replace(minute=0, second=0, microsecond=0)
                       for o in outcomes if o.post == "sent")
    return max(per_hour.values(), default=0)


def compare(outcomes: list[Outcome], group_status: dict[str, str]) -> dict[str, list[Outcome]]:
    """Each issue sorted by how the old group and the new triggers differ.

    group_status: issue id -> "sent" | "held" (what StockController's ledger says); an issue it did not
    take is absent. -> {"same": [...], "now_sent": [...], "now_held": [...], "no_longer": [...]}
    """
    out: dict[str, list[Outcome]] = defaultdict(list)
    for o in outcomes:
        old = group_status.get(o.issue.id, "none")
        if old == o.post:
            out["same" if old != "none" else "neither"].append(o)
        elif o.post == "sent":
            out["now_sent"].append(o)
        elif o.post == "held":
            out["now_held"].append(o)
        else:
            out["no_longer"].append(o)
    return dict(out)


def busiest_minutes(web: list[tuple[str, datetime]], cards: list[datetime], *, channel: str) -> dict:
    """Per minute on one channel: web app alerts and trigger cards together, against its budget.

    web: (channel name, delivered or queued at) for each web app alert; cards: when each trigger card
    would be queued. -> {"max_web": n, "max_cards": n, "max_both": n, "web_delayed_minutes": n}
    A web alert is delayed only when web alerts alone pass the channel's minute budget, because web
    alerts go first and cards may use half at most.
    """
    web_per_minute = Counter(at.replace(second=0, microsecond=0) for name, at in web if name == channel)
    card_per_minute = Counter(at.replace(second=0, microsecond=0) for at in cards)
    minutes = set(web_per_minute) | set(card_per_minute)
    both = Counter({m: web_per_minute[m] + min(card_per_minute[m], CHANNEL_PER_MINUTE // 2) for m in minutes})
    return {"max_web": max(web_per_minute.values(), default=0), "max_cards": max(card_per_minute.values(), default=0),
            "max_both": max(both.values(), default=0),
            "web_delayed_minutes": sum(1 for m in web_per_minute if web_per_minute[m] > CHANNEL_PER_MINUTE)}


OUTCOME_ORDER = ("sent", "held", "none")
#: The triggers' outcomes: also "already", an issue the channel had a card about before.
TRIGGER_ORDER = ("sent", "held", "already", "none")


def crosstab(outcomes: list[Outcome], group_status: dict[str, str]) -> dict[tuple[str, str], int]:
    """Every issue counted once by (what the group did, what the triggers would do); the cells add up to the issues.

    >>> i = lambda n: Issue(str(n), "count_gap", "high", "915", "BRI", "t", datetime(2026, 12, 7))
    >>> out = [Outcome(i(1), ["counts_match"], "sent"), Outcome(i(2), [], "none")]
    >>> table = crosstab(out, {"1": "held"})
    >>> table[("held", "sent")], table[("none", "none")], sum(table.values())
    (1, 1, 2)
    """
    table = {(g, t): 0 for g in OUTCOME_ORDER for t in TRIGGER_ORDER}
    for o in outcomes:
        table[(group_status.get(o.issue.id, "none"), o.post)] += 1
    return table


def outside(group_status: dict[str, str], outcomes: list[Outcome]) -> Counter:
    """What the group did with issues the preview does not cover (another kind, or announced before the
    window), by outcome, so the group's own totals reconcile.

    >>> i = Issue("1", "count_gap", "high", "915", "BRI", "t", datetime(2026, 12, 7))
    >>> outside({"1": "sent", "9": "held"}, [Outcome(i, [], "none")])
    Counter({'held': 1})
    """
    covered = {o.issue.id for o in outcomes}
    return Counter(status for issue_id, status in group_status.items() if issue_id not in covered)
