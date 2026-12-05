"""Chunk 302 (eSmart Eye v2, phase 3): the checks of the Health check page.

The v2 design shows a page of checks ("Counts match the system", "Deliveries will leave
complete") instead of figures. Nothing in the app was a check; there were advisories, a fill
rate with a target and a freshness share. This chunk names the checks once, in a registry, and
works each one's status out from what the agents and the figures already say, per site and per
company. Nothing is invented: a check with no source is "not set up", and a site with nothing
to judge says "no data" rather than "passing" (owner, 5 Dec 2026).

Pinned here
-----------
    the list      eight checks in four areas; two are not set up, each with the agent's own reason
    the rule      an open or acknowledged HIGH issue fails the check; a MEDIUM one, or a figure
                  under its target, is "keep an eye"; a snoozed issue never fails it and never
                  lets it pass; nothing to judge is "no data"
    the count     the pass rate counts only the checks that were judged: not the ones that are
                  not set up, and not the ones with no data
    per site      a site's row holds its own issues and figures and no other site's
    the row       SITE#<id>#CHECKS per site and for all sites, under the company's key
"""

import uuid
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import delete

from app.config.database import async_session
from app.persistence.models.advisory import Advisory, AdvisoryAgent
from app.persistence.models.analytics_at_risk import AnalyticsAtRiskDelivery
from app.persistence.repositories.site_repository import SiteRepository
from app.services.checks import registry, site_checks
from app.services.checks.registry import Facts, IssueFact
from app.services.teams.mirror import InMemoryMirrorWriter
from app.services.teams.sites import Site
from tests.golden import plant

CC = "test_chunk302"
NOW = datetime(2026, 9, 18, 12, 0, tzinfo=timezone.utc)  # 13:00 in London, the planted day
TODAY = date(2026, 9, 18)


def _issue(kind: str, severity: str = "high", status: str = "open", title: str = "x") -> IssueFact:
    return IssueFact(id="i", kind=kind, severity=severity, status=status, title=title, snoozed_until=None)


def _facts(**over) -> Facts:
    base = dict(issues=(), has_counts=True, lines_today=120, lines_week=900, deliveries_today=12, fill_rate=0.991,
                fill_target=0.98, unsealed_share=0.05, has_freshness=True, share_limit=0.20)
    return Facts(**{**base, **over})


def _by_id(checks: list[dict]) -> dict[str, dict]:
    return {c["id"]: c for c in checks}


# ==================================================== 1. the list


def test_the_registry_names_eight_checks_in_four_areas_and_two_are_not_set_up():
    assert [(c.area, c.name) for c in registry.CHECKS] == [
        ("Stock", "Counts match the system"),
        ("Stock", "Pick locations have stock"),
        ("Stock", "Nothing is about to run out"),
        ("Picking", "Lines are picked in full"),
        ("Picking", "No item is short again and again"),
        ("Picking", "Enough pickers on shift"),
        ("Deliveries", "Deliveries will leave complete"),
        ("Planning", "Data is arriving"),
    ]
    off = {c.id: c.off_reason for c in registry.CHECKS if c.off_reason}
    # the reasons are the agents' own words, not a second copy
    assert off == {"about_to_run_out": "needs supplier purchase-order due dates; not in the data",
                   "enough_pickers": "needs the rostered capacity per shift; no roster source exists"}
    assert all(c.what for c in registry.CHECKS)


# ==================================================== 2. the rule


def test_everything_judged_and_clean_is_passing():
    checks = _by_id(registry.judge_all(_facts()))
    assert {c["status"] for c in checks.values()} == {"passing", "not_set_up"}
    assert checks["picked_in_full"]["result"] == "99.1 in 100 · aim is 98"
    assert checks["counts_match"]["result"] == "All counts match"


def test_an_open_or_acknowledged_high_issue_fails_its_check_only():
    for status in ("open", "acknowledged"):
        checks = _by_id(registry.judge_all(_facts(issues=(_issue("count_gap", "high", status),))))
        assert checks["counts_match"]["status"] == "failing"
        assert checks["counts_match"]["result"] == "1 location doesn't match"
        assert checks["locations_have_stock"]["status"] == "passing"


def test_a_medium_issue_or_a_figure_under_its_target_is_keep_an_eye():
    checks = _by_id(registry.judge_all(_facts(issues=(_issue("empty_location", "medium"), _issue("chronic_short", "medium")),
                                              fill_rate=0.912, unsealed_share=0.31)))
    assert [checks[i]["status"] for i in ("locations_have_stock", "short_again", "picked_in_full", "data_arriving")] == ["watch"] * 4
    assert checks["picked_in_full"]["result"] == "91.2 in 100 · aim is 98"
    assert checks["data_arriving"]["result"] == "31% of calls still arriving"


def test_a_snoozed_issue_neither_fails_its_check_nor_lets_it_look_healthy():
    snoozed = _issue("delivery_at_risk", "high", "snoozed", title="Route R14 likely to leave 24 lines behind")
    check = _by_id(registry.judge_all(_facts(issues=(snoozed,))))["leave_complete"]
    assert check["status"] == "watch" and check["result"] == "1 snoozed"
    assert check["issues"] == [] and [s["title"] for s in check["snoozed"]] == ["Route R14 likely to leave 24 lines behind"]
    assert (check["issue_count"], check["snoozed_count"]) == (0, 1)
    # beside a live one the live one decides, and the snoozed one is still listed apart
    both = _by_id(registry.judge_all(_facts(issues=(snoozed, _issue("delivery_at_risk", "high")))))["leave_complete"]
    assert (both["status"], both["issue_count"], both["snoozed_count"]) == ("failing", 1, 1)


def test_nothing_to_judge_is_no_data_not_passing():
    empty = _facts(has_counts=False, lines_today=0, lines_week=0, deliveries_today=0, fill_rate=None, has_freshness=False,
                   unsealed_share=None)
    checks = _by_id(registry.judge_all(empty))
    assert {c["status"] for c in checks.values()} == {"no_data", "not_set_up"}
    assert checks["picked_in_full"]["result"] == "Nothing picked today"
    # an issue is something to judge even on a quiet day
    quiet = _by_id(registry.judge_all(_facts(has_counts=False, issues=(_issue("count_gap"),))))
    assert quiet["counts_match"]["status"] == "failing"


def test_the_pass_rate_counts_only_the_checks_that_were_judged():
    judged = registry.judge_all(_facts(issues=(_issue("count_gap"), _issue("chronic_short", "medium")), deliveries_today=0))
    counts = registry.counts_of(judged)
    assert counts == {"failing": 1, "watch": 1, "passing": 3, "no_data": 1, "not_set_up": 2, "judged": 5, "total": 8}


# ==================================================== 3. per site, on a planted tenant


def _delivery(number, *, warehouse="BRI", tier="none"):
    return AnalyticsAtRiskDelivery(
        customer_code=CC, delivery_number=number, departure_date=TODAY, departure_at=NOW + timedelta(hours=3),
        route="R1", warehouse=warehouse, status="open", tier=tier, lines_confirmed=1, lines_expected=5, lines_picked=1,
        packages_created=0, packages_loaded=0, customer_name="Sample Customer", rule_version="v3", last_evaluated_at=NOW)


def _advisory(title, kind, *, severity="high", agent="stock", site="BRI", status="open"):
    return Advisory(id=uuid.uuid4(), customer_code=CC, site_id=site, agent=agent, severity=severity, title=title,
                    kind=kind, status=status, dedup_key=uuid.uuid4().hex, source={}, about={}, actions=[])


@pytest.fixture
async def planted():
    await plant.plant_analytics(CC, week=True)
    async with async_session() as db:
        for order, (site, name) in enumerate((("BRI", "Brighton"), ("LON", "London"))):
            await SiteRepository(db).upsert(CC, site, name, sort_order=order)
        db.add_all([_delivery("D2", tier="at_risk"), _delivery("D3")])
        db.add_all([_advisory("KALE at K03A: counted 6, system 9", "count_gap"),
                    _advisory("Route R1 likely to leave 4 lines behind", "delivery_at_risk", agent="delivery", status="acknowledged"),
                    _advisory("Location M05A empty 4 times", "empty_location", agent="location", severity="medium")])
        # the three running agents looked a few minutes ago; that is when their checks were "last checked"
        db.add_all([AdvisoryAgent(customer_code=CC, agent=name, last_run_at=NOW - timedelta(minutes=minutes))
                    for name, minutes in (("stock", 9), ("location", 20), ("delivery", 3))])
        await db.commit()
    yield
    async with async_session() as db:
        await db.execute(delete(AdvisoryAgent).where(AdvisoryAgent.customer_code == CC))
        await db.execute(delete(AnalyticsAtRiskDelivery).where(AnalyticsAtRiskDelivery.customer_code == CC))
        await db.execute(delete(Advisory).where(Advisory.customer_code == CC))
        for site in ("BRI", "LON"):
            await SiteRepository(db).remove(CC, site)
        await db.commit()
    await plant.wipe_analytics(CC)


async def test_a_sites_row_holds_its_own_checks_with_their_issues(planted):
    async with async_session() as db:
        row = await site_checks.compute(db, CC, Site("BRI", "Brighton"), now=NOW)
    assert (row["site_id"], row["scope"], row["available"]) == ("BRI", "Brighton", True)
    checks = _by_id(row["checks"])
    assert checks["counts_match"]["status"] == "failing"
    assert [i["title"] for i in checks["counts_match"]["issues"]] == ["KALE at K03A: counted 6, system 9"]
    assert checks["leave_complete"]["status"] == "failing"  # acknowledged, still not resolved
    assert checks["locations_have_stock"]["status"] == "watch"
    assert checks["about_to_run_out"]["status"] == "not_set_up" and checks["enough_pickers"]["status"] == "not_set_up"
    assert row["counts"]["total"] == 8 and row["counts"]["judged"] + row["counts"]["no_data"] == 6
    assert all(c["last_checked"] for c in row["checks"] if c["status"] not in ("not_set_up", "no_data"))
    # an agent's check was last checked when the agent last ran, a figure's when the row was built
    assert checks["leave_complete"]["last_checked"] == (NOW - timedelta(minutes=3)).astimezone(ZoneInfo("Europe/London")).isoformat()
    assert checks["leave_complete"]["runs"] == "Runs every 5 minutes"
    assert checks["about_to_run_out"]["last_checked"] is None and checks["about_to_run_out"]["runs"] is None


async def test_a_site_with_no_data_says_no_data_and_carries_no_other_sites_issues(planted):
    async with async_session() as db:
        row = await site_checks.compute(db, CC, Site("LON", "London"), now=NOW)
    checks = _by_id(row["checks"])
    assert {checks[i]["status"] for i in ("counts_match", "locations_have_stock", "picked_in_full", "short_again", "leave_complete")} == {"no_data"}
    assert all(c["issues"] == [] for c in row["checks"])
    assert (row["counts"]["judged"], row["counts"]["passing"], row["counts"]["failing"]) == (row["counts"]["judged"], 0, 0)


async def test_the_sweep_mirrors_every_site_and_all_sites(planted):
    mirror = InMemoryMirrorWriter()
    assert await site_checks.sweep_once(mirror, only=[CC]) == [CC]
    assert sorted(sk for _, sk in mirror.items) == ["SITE#BRI#CHECKS", "SITE#LON#CHECKS", "SITE#all#CHECKS"]
    assert await site_checks.sweep_once(InMemoryMirrorWriter(fail=True), only=[CC]) == []


def test_a_check_names_the_issue_kind_it_reads_so_the_page_can_open_issues_on_it():
    # "Show what failed" opens Issues on the failing checks' kinds; a figure has no kind
    checks = _by_id(registry.judge_all(_facts()))
    assert checks["counts_match"]["kind"] == "count_gap"
    assert checks["leave_complete"]["kind"] == "delivery_at_risk"
    assert checks["picked_in_full"]["kind"] is None and checks["enough_pickers"]["kind"] is None
