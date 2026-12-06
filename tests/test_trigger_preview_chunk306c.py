"""Chunk 306c: the StockController dry run decides exactly as the triggers will, and keeps the cap.

The preview is pure (it runs on the server before the migrations), so it carries its own copy of the
matching rule; these tests pin that copy to the real one, and pin that two replacement triggers on one
channel never send more than the group's five cards an hour. Made-up issues.
"""

import itertools
from datetime import datetime, timedelta, timezone

from app.persistence.models.teams_trigger import TeamsTrigger
from app.services.triggers import firing, preview, store

T0 = datetime(2026, 12, 7, 10, 0, tzinfo=timezone.utc)


def _issue(i: int, kind="count_gap", severity="high", minutes=0, company="915", site="BRI") -> preview.Issue:
    return preview.Issue(str(i), kind, severity, company, site, f"issue {i}", T0 + timedelta(minutes=minutes))


def test_the_preview_rule_is_the_firing_rule_for_every_case():
    kinds = ["count_gap", "chronic_short", "empty_location", "delivery_at_risk", "other"]
    for check_id, sev, days, kind, severity, weekday, company, site in itertools.product(
            preview.KIND_OF_CHECK, ("high", "medium"), ("any", "weekdays"), kinds, ("high", "medium", "low"),
            (0, 6), ("915", "920"), ("BRI", None)):
        spec = preview.TriggerSpec(check_id, sev, days=days, all_sites=False, site_ids=("BRI",), company="915")
        real = TeamsTrigger(check_id=check_id, min_severity=sev, days=days, all_sites=False, site_ids=["BRI"],
                            company="915")
        issue = preview.Issue("1", kind, severity, company, site, "t", T0)
        assert preview.matches(spec, issue, local_weekday=weekday) == firing.matches(real, issue, local_weekday=weekday)


def test_the_preview_knows_the_same_four_checks_as_the_registry():
    assert {c: k.kind for c, k in store.ISSUE_CHECKS.items()} == preview.KIND_OF_CHECK


def test_two_replacement_triggers_never_send_more_than_five_an_hour_together():
    issues = [_issue(i, minutes=i) for i in range(6)] + \
             [_issue(10 + i, kind="chronic_short", severity="medium", minutes=10 + i) for i in range(4)] + \
             [_issue(20, minutes=65)]
    specs = [preview.TriggerSpec("counts_match", "high", company="915"),
             preview.TriggerSpec("short_again", "medium", company="915")]
    outcomes = preview.simulate(issues, specs, weekday_of=lambda i: 0)
    assert preview.max_sent_in_an_hour(outcomes) == 5
    posts = [o.post for o in outcomes]
    assert posts.count("sent") == 6 and posts.count("held") == 5   # 5 in the first hour, 1 in the next


def test_the_comparison_shows_medium_repeated_shorts_the_group_never_sent():
    issues = [_issue(1), _issue(2, kind="chronic_short", severity="medium", minutes=1)]
    specs = [preview.TriggerSpec("counts_match", "high", company="915"),
             preview.TriggerSpec("short_again", "medium", company="915")]
    diff = preview.compare(preview.simulate(issues, specs, weekday_of=lambda i: 0), {"1": "sent"})
    assert [o.issue.id for o in diff["same"]] == ["1"]
    assert [o.issue.id for o in diff["now_sent"]] == ["2"]


def test_an_issue_the_channel_already_had_is_skipped_and_uses_no_slot():
    issues = [_issue(i, minutes=i) for i in range(7)]
    specs = [preview.TriggerSpec("counts_match", "high", company="915")]
    outcomes = preview.simulate(issues, specs, weekday_of=lambda i: 0, already={"0", "1"})
    assert [o.post for o in outcomes] == ["already", "already", "sent", "sent", "sent", "sent", "sent"]


def test_web_alerts_wait_only_when_they_alone_pass_the_channel_budget():
    minute = T0
    web = [("stock-info", minute)] * 3
    cards = [minute] * 30
    stats = preview.busiest_minutes(web, cards, channel="stock-info")
    assert stats == {"max_web": 3, "max_cards": 30, "max_both": 13, "web_delayed_minutes": 0}


def test_the_reconciliation_counts_every_issue_once_and_the_groups_others_apart():
    issues = [_issue(1), _issue(2, minutes=1), _issue(3, kind="chronic_short", severity="medium", minutes=2),
              _issue(4, severity="medium", minutes=3)]
    specs = [preview.TriggerSpec("counts_match", "high", company="915"),
             preview.TriggerSpec("short_again", "medium", company="915")]
    outcomes = preview.simulate(issues, specs, weekday_of=lambda i: 0)
    group = {"1": "sent", "2": "held", "99": "sent"}      # 99: an issue outside the window
    table = preview.crosstab(outcomes, group)
    assert sum(table.values()) == len(issues)
    assert (table[("sent", "sent")], table[("held", "sent")], table[("none", "sent")], table[("none", "none")]) == (1, 1, 1, 1)
    assert preview.outside(group, outcomes) == {"sent": 1}
    # the group's own totals: its cells plus what lies outside
    assert sum(n for (g, _t), n in table.items() if g == "sent") + preview.outside(group, outcomes)["sent"] == 2
