"""Chunk 336: stock level settings per site and per item, and the gaps not raised.

Every number that decides a stock level was a constant: the size limits per unit, the noise rules
(2% for high, 10% and 2 units below it) and the release limits (10 high, 5 medium). A site can now
set its own, and so can one item at a site; the item's setting wins over the site's, the site's
over the default. Every raised row names the numbers it used, and every gap the rules hid is
listed with its reason (owner, 15 Dec 2026).

Pinned here
-----------
    rules      item over site over default, one setting at a time, a size or release pair whole
    words      a raised row names a site's or an item's number; a hidden gap says why
    checks     a setting outside its bounds is refused with words a person can act on
"""
from decimal import Decimal

import pytest

from app.services.advisories import levels


# ==================================================== 1. the rules


def test_an_items_setting_wins_over_its_sites_and_the_sites_over_the_default():
    settings = {("BRI", None): {"count.KG.high": Decimal("25"), "count.KG.medium": Decimal("5"),
                                "noise.high_share": Decimal("0.03")},
                ("BRI", "104562"): {"noise.high_share": Decimal("0.05")}}
    garlic = levels.rules_for(settings, "BRI", "104562", "KG")
    potato = levels.rules_for(settings, "BRI", "205001", "KG")
    london = levels.rules_for(settings, "LON", "104562", "KG")
    assert (garlic.count_limits["KG"], garlic.high_share) == ((Decimal("25"), Decimal("5")), Decimal("0.05"))
    assert (potato.count_limits["KG"], potato.high_share) == ((Decimal("25"), Decimal("5")), Decimal("0.03"))
    assert london == levels.DEFAULT_RULES


def test_the_same_gap_is_high_at_london_and_medium_at_brighton_with_its_own_kg_limits():
    brighton = levels.rules_for({("BRI", None): {"count.KG.high": Decimal("25"), "count.KG.medium": Decimal("5")}},
                                "BRI", "205001", "KG")
    assert levels.judge_count(Decimal("85"), Decimal("100"), "KG").severity == "high"
    judged = levels.judge_count(Decimal("85"), Decimal("100"), "KG", brighton)
    assert (judged.severity, judged.reason) == ("medium", "Medium: from 5 kg, under 25 kg (this site)")


def test_a_hidden_gap_says_why_and_an_items_own_rule_can_raise_it():
    assert levels.judge_count(Decimal("1340"), Decimal("1353"), "EA").reason == \
        "Not raised: 1.0% of the balance, under 2%"
    lemon = levels.rules_for({("BRI", "300120"): {"noise.high_share": Decimal("0.005")}}, "BRI", "300120", "EA")
    judged = levels.judge_count(Decimal("1340"), Decimal("1353"), "EA", lemon)
    assert judged.severity == "high"
    assert judged.reason == "High: 12 each or more, and 0.5% of the balance or more (this item)"
    assert judged.share_text == "13 each, 1.0% of the balance, high needs 0.5%"


def test_release_limits_follow_the_item_then_the_site_then_the_default():
    rocket = levels.rules_for({("BRI", "400200"): {"release.high": Decimal("6"), "release.medium": Decimal("3")}},
                              "BRI", "400200", None)
    assert levels.judge_release(4).reason == "Not raised: short on 4 releases, medium needs 5"
    assert levels.judge_release(4, rocket).reason == "Medium: short on 3 to 5 releases (this item)"


# ==================================================== 2. the checks


@pytest.mark.parametrize("group, unit, scope, values, words", [
    ("count", "KG", "site", {"high": "5", "medium": "25"}, "high must be above medium"),
    ("count", "KG", "site", {"high": "5", "medium": "0"}, "medium must be above 0"),
    ("count", "CS", "site", {"high": "2.5", "medium": "1"}, "whole number"),
    ("count", "LB", "site", {"high": "5", "medium": "1"}, "unit must be one of CS, EA, KG"),
    ("count", "KG", "site", {"high": "20000", "medium": "1"}, "at most 10000"),
    ("noise", None, "item", {"high_share": "0"}, "between 0.1% and 100%"),
    ("noise", None, "item", {"loudness": "3"}, "unknown setting loudness"),
    ("release", None, "site", {"high": "5", "medium": "5"}, "high must be above medium"),
    ("release", None, "site", {"high": "6", "medium": "2.5"}, "whole number"),
])
def test_a_setting_outside_its_bounds_is_refused_with_words_a_person_can_act_on(group, unit, scope, values, words):
    with pytest.raises(ValueError, match=words):
        levels.checked_values(group, values, unit=unit, scope=scope)


def test_checked_values_are_stored_under_their_keys_with_shares_as_fractions():
    assert levels.checked_values("count", {"high": "25", "medium": "5"}, unit="KG", scope="site") == {
        "count.KG.high": Decimal("25"), "count.KG.medium": Decimal("5")}
    assert levels.checked_values("count", {"high": "3", "medium": "1"}, unit="CS", scope="item") == {
        "count.high": Decimal("3"), "count.medium": Decimal("1")}
    assert levels.checked_values("noise", {"high_share": "0.5", "gap_units": "1"}, unit=None, scope="item") == {
        "noise.high_share": Decimal("0.005"), "noise.gap_units": Decimal("1")}
    assert levels.checked_values("release", {"high": "8", "medium": "3"}, unit=None, scope="site") == {
        "release.high": Decimal("8"), "release.medium": Decimal("3")}


# ==================================================== 3. the commands

import uuid  # noqa: E402
from datetime import datetime, timedelta, timezone  # noqa: E402

from sqlalchemy import delete, select  # noqa: E402

from app.config.database import async_session  # noqa: E402
from app.persistence.models.access import AuditEvent  # noqa: E402
from app.persistence.models.advisory import StockLevelSetting  # noqa: E402
from app.persistence.models.analytics_lookup import AnalyticsLookupValue  # noqa: E402
from app.persistence.models.customer import Customer  # noqa: E402
from app.persistence.models.tenant_site import TenantSite  # noqa: E402
from app.services.access.people import users  # noqa: E402
from app.services.advisories import level_commands  # noqa: E402
from app.services.teams.command_outcome import Refused  # noqa: E402
from app.services.teams.commands import is_data_action  # noqa: E402
from app.services.teams.contracts import Command, QuestionJob  # noqa: E402
from app.services.teams.mirror import InMemoryMirrorWriter  # noqa: E402
from tests.company_fixtures import COMPANY, enabled_company  # noqa: E402

CC = "test_c336"
NOW = datetime(2026, 12, 15, 10, 0, tzinfo=timezone.utc)
SUPER = users.Actor.system("superadmin")


async def _wipe() -> None:
    async with async_session() as db:
        for model in (AnalyticsLookupValue, AuditEvent, StockLevelSetting):
            await db.execute(delete(model).where(model.customer_code == CC))
        await db.execute(delete(Customer).where(Customer.customer_code == CC))
        await db.commit()


@pytest.fixture
async def people():
    await _wipe()
    async with async_session() as db:
        db.add(Customer(customer_code=CC, display_name="C336", timezone="Europe/London"))
        await db.flush()
        db.add(enabled_company(CC))
        db.add_all([TenantSite(customer_code=CC, site_id="BRI", name="Brighton", sort_order=1),
                    TenantSite(customer_code=CC, site_id="LON", name="London", sort_order=2)])
        db.add_all([AnalyticsLookupValue(customer_code=CC, lookup="item description", key="104562", company=COMPANY,
                                         attribute=attr, value=value, valid_from=NOW - timedelta(days=30), valid_to=None)
                    for attr, value in (("ItemDescription", "Garlic"), ("basic_uom", "KG"))])
        await db.commit()
        for object_id, name, role, sites in (("u-sup", "Sam", "supervisor", ("BRI",)), ("u-ops", "Olu", "ops_manager", None),
                                             ("u-adm", "Ada", "admin", None), ("u-pick", "Pat", "picker", ("BRI",))):
            await users.create_user(db, CC, object_id, actor=SUPER, now=NOW, send_welcome=False, change=users.UserChange(
                display_name=name, role_code=role, site_ids=sites or (), all_sites=sites is None))
        await db.commit()
    yield
    await _wipe()


def _job(sender: str, kind: str, payload: dict) -> QuestionJob:
    return QuestionJob(job_id=f"j-{uuid.uuid4()}", tenant_id="t", customer_code=CC, conversation_id="c",
                       sender_object_id=sender, sender_name=sender, question=kind, source="tab", site_id="BRI",
                       command=Command(kind=kind, by=sender, payload=payload))


async def _settings() -> dict:
    async with async_session() as db:
        rows = (await db.execute(select(StockLevelSetting).where(StockLevelSetting.customer_code == CC))).scalars()
        return {(r.site_id, r.item_number, r.setting): r.value for r in rows}


async def test_a_supervisor_sets_their_own_site_and_the_receipt_says_what_changed(people):
    mirror = InMemoryMirrorWriter()
    out = await level_commands.run(_job("u-sup", "stock_levels_set", {
        "site_id": "BRI", "group": "count", "unit": "KG", "values": {"high": "25", "medium": "5"}}), mirror=mirror, now=NOW)
    assert out.text == "Brighton KG: high 25 kg, medium 5 kg (was 10 kg and 2 kg, default)"
    assert await _settings() == {("BRI", None, "count.KG.high"): Decimal("25"), ("BRI", None, "count.KG.medium"): Decimal("5")}
    async with async_session() as db:
        audit = (await db.execute(select(AuditEvent).where(AuditEvent.customer_code == CC,
                                                           AuditEvent.action == "stock_levels.set"))).scalar_one()
    assert (audit.decision, audit.site_id, audit.capability_code) == ("allowed", "BRI", "set_stock_levels")
    assert audit.detail["before"] == {} and audit.detail["after"] == {"count.KG.high": "25", "count.KG.medium": "5"}


async def test_a_supervisor_is_refused_on_another_site_and_the_refusal_is_audited(people):
    with pytest.raises(Refused, match="London is not one of your sites"):
        await level_commands.run(_job("u-sup", "stock_levels_set", {
            "site_id": "LON", "group": "release", "values": {"high": "8", "medium": "3"}}), mirror=InMemoryMirrorWriter(), now=NOW)
    assert await _settings() == {}
    async with async_session() as db:
        audit = (await db.execute(select(AuditEvent).where(AuditEvent.customer_code == CC,
                                                           AuditEvent.action == "stock_levels.set"))).scalar_one()
    assert (audit.decision, audit.site_id) == ("refused", "LON")


async def test_an_ops_manager_and_an_admin_set_any_site_and_a_picker_sets_none(people):
    for sender in ("u-ops", "u-adm"):
        await level_commands.run(_job(sender, "stock_levels_set", {
            "site_id": "LON", "group": "noise", "values": {"high_share": "3"}}), mirror=InMemoryMirrorWriter(), now=NOW)
    assert await _settings() == {("LON", None, "noise.high_share"): Decimal("0.03")}
    with pytest.raises(Refused, match="may not set stock levels"):
        await level_commands.run(_job("u-pick", "stock_levels_set", {
            "site_id": "BRI", "group": "noise", "values": {"high_share": "3"}}), mirror=InMemoryMirrorWriter(), now=NOW)


async def test_an_items_settings_use_its_own_unit_and_an_unknown_item_is_refused(people):
    out = await level_commands.run(_job("u-sup", "stock_levels_set", {
        "site_id": "BRI", "item": "104562", "group": "count", "values": {"high": "4", "medium": "1.5"}}),
        mirror=InMemoryMirrorWriter(), now=NOW)
    assert out.text == "Brighton, Garlic (104562): high 4 kg, medium 1.5 kg (was 10 kg and 2 kg, default)"
    assert await _settings() == {("BRI", "104562", "count.high"): Decimal("4"), ("BRI", "104562", "count.medium"): Decimal("1.5")}
    with pytest.raises(Refused, match="item 999999 is not known"):
        await level_commands.run(_job("u-sup", "stock_levels_set", {
            "site_id": "BRI", "item": "999999", "group": "release", "values": {"high": "8", "medium": "3"}}),
            mirror=InMemoryMirrorWriter(), now=NOW)


async def test_a_bad_value_is_refused_and_nothing_is_stored(people):
    with pytest.raises(Refused, match="high must be above medium"):
        await level_commands.run(_job("u-sup", "stock_levels_set", {
            "site_id": "BRI", "group": "count", "unit": "KG", "values": {"high": "5", "medium": "25"}}),
            mirror=InMemoryMirrorWriter(), now=NOW)
    assert await _settings() == {}


async def test_reset_takes_a_group_back_to_the_level_above(people):
    for payload in ({"site_id": "BRI", "group": "release", "values": {"high": "8", "medium": "3"}},
                    {"site_id": "BRI", "group": "noise", "values": {"high_share": "3"}}):
        await level_commands.run(_job("u-sup", "stock_levels_set", payload), mirror=InMemoryMirrorWriter(), now=NOW)
    out = await level_commands.run(_job("u-sup", "stock_levels_reset", {"site_id": "BRI", "group": "release"}),
                                   mirror=InMemoryMirrorWriter(), now=NOW)
    assert out.text == "Brighton release limits back to the default (10 and 5)"
    assert await _settings() == {("BRI", None, "noise.high_share"): Decimal("0.03")}


def test_stock_level_changes_are_refused_on_test_data():
    assert is_data_action("stock_levels_set") and is_data_action("stock_levels_reset")


# ==================================================== 4. the stock agent and the Not raised list

from zoneinfo import ZoneInfo  # noqa: E402

from app.persistence.models.advisory import Advisory, AdvisoryAgent, StockNotRaised  # noqa: E402
from app.persistence.models.analytics_fact import AnalyticsFact  # noqa: E402
from app.services.advisories import level_mirror, runner  # noqa: E402
from app.services.advisories.agents import stock as stock_agent  # noqa: E402

TZ = ZoneInfo("Europe/London")


def _count(item: str, location: str, counted: str, balance: str, warehouse: str = "BRI") -> AnalyticsFact:
    when = NOW - timedelta(minutes=30)
    return AnalyticsFact(
        id=uuid.uuid4(), customer_code=CC, source_transaction_id=uuid.uuid4(), source_started_at=when,
        source_version_hash=uuid.uuid4().hex[:8], revision=1, event_time=when, business_date=when.astimezone(TZ).date(),
        method="ReportCount", status="success", transaction_name="Quick Stock Count", company=COMPANY,
        warehouse=warehouse, item_number=item, user_name="COUNTER1", created_at=when,
        attributes={"CountedQuantity": counted, "BalanceQuantity": balance, "InventoryNumber": f"5{warehouse}",
                    "Location": location, "LotNumber": "L1"})


def _releases(*rows, truncated: bool = False):
    async def read(_db, _spec, _customer):
        return {"truncated": truncated, "rows": [
            {"dimensions": [item, f"Item {item}", "BRI", COMPANY], "rows": n, "shortfall": "-5"} for item, n in rows]}
    return read


@pytest.fixture
async def counted(people):
    async with async_session() as db:
        for item, name, unit in (("205001", "Agria", "KG"), ("300120", "Lemon", "EA"), ("400200", "Rocket", "EA")):
            db.add_all([AnalyticsLookupValue(customer_code=CC, lookup="item description", key=item, company=COMPANY,
                                             attribute=attr, value=value, valid_from=NOW - timedelta(days=30), valid_to=None)
                        for attr, value in (("ItemDescription", name), ("basic_uom", unit))])
        db.add_all([_count("205001", "M05A", "85", "100", "BRI"), _count("205001", "M05A", "85", "100", "LON"),
                    _count("300120", "H01A", "1340", "1353", "BRI")])
        db.add(AdvisoryAgent(customer_code=CC, agent="stock", enabled=True, cadence_seconds=900, updated_by="t"))
        await db.commit()
    yield
    async with async_session() as db:
        for model in (AnalyticsFact, Advisory, AdvisoryAgent, StockNotRaised):
            await db.execute(delete(model).where(model.customer_code == CC))
        await db.commit()


async def _run(monkeypatch, releases=None) -> dict:
    monkeypatch.setattr(stock_agent, "aggregate_releases", releases or _releases(("400200", 4), ("104568", 26)))
    async with async_session() as db:
        switch = (await db.execute(select(AdvisoryAgent).where(AdvisoryAgent.customer_code == CC))).scalar_one()
        await runner.run_agent(db, CC, switch, now=NOW, tz=TZ)
        await db.commit()
        rows = (await db.execute(select(Advisory).where(Advisory.customer_code == CC, Advisory.status != "resolved"))).scalars()
        return {row.dedup_key: (row.severity, row.source.get("level_reason")) for row in rows}


async def _hidden() -> dict:
    async with async_session() as db:
        rows = (await db.execute(select(StockNotRaised).where(StockNotRaised.customer_code == CC))).scalars()
        return {(r.site_id, r.item_number, r.location): r.reason for r in rows}


async def _set(payload: dict) -> None:
    await level_commands.run(_job("u-adm", "stock_levels_set", payload), mirror=InMemoryMirrorWriter(), now=NOW)


async def test_the_agent_judges_each_site_by_its_own_settings(counted, monkeypatch):
    before = await _run(monkeypatch)
    assert before["count:205001:M05A:BRI"][0] == "high" and before["count:205001:M05A:LON"][0] == "high"
    await _set({"site_id": "BRI", "group": "count", "unit": "KG", "values": {"high": "25", "medium": "5"}})
    after = await _run(monkeypatch)
    assert after["count:205001:M05A:BRI"] == ("medium", "Medium: from 5 kg, under 25 kg (this site)")
    assert after["count:205001:M05A:LON"][0] == "high"


async def test_hidden_gaps_and_short_items_are_listed_with_why_and_an_items_rule_raises_one(counted, monkeypatch):
    found = await _run(monkeypatch)
    assert "count:300120:H01A:BRI" not in found and "chronic:400200:BRI" not in found
    assert await _hidden() == {
        ("BRI", "300120", "H01A"): "Not raised: 1.0% of the balance, under 2%",
        ("BRI", "400200", None): "Not raised: short on 4 releases, medium needs 5"}
    await _set({"site_id": "BRI", "item": "300120", "group": "noise", "values": {"high_share": "0.5"}})
    await _set({"site_id": "BRI", "item": "400200", "group": "release", "values": {"high": "6", "medium": "3"}})
    found = await _run(monkeypatch)
    assert found["count:300120:H01A:BRI"][0] == "high"
    assert found["chronic:400200:BRI"] == ("medium", "Medium: short on 3 to 5 releases (this item)")
    assert await _hidden() == {}


async def test_a_release_read_cut_off_keeps_the_last_list_of_short_items(counted, monkeypatch):
    await _run(monkeypatch)
    await _run(monkeypatch, _releases(("104568", 26), truncated=True))
    assert ("BRI", "400200", None) in await _hidden()


async def test_each_sites_levels_row_carries_its_settings_and_its_hidden_gaps(counted, monkeypatch):
    await _run(monkeypatch)
    await _set({"site_id": "BRI", "group": "count", "unit": "KG", "values": {"high": "25", "medium": "5"}})
    await _set({"site_id": "BRI", "item": "300120", "group": "noise", "values": {"high_share": "1.5"}})
    mirror = InMemoryMirrorWriter()
    async with async_session() as db:
        assert sorted(await level_mirror.mirror_customer(db, mirror, CC, now=NOW)) == ["BRI", "LON"]
    import json
    row = json.loads(mirror.items[(f"EYE#{CC}", f"CO#{COMPANY}#SITE#BRI#LEVELS")].payload_json)
    assert row["defaults"]["count"]["KG"] == {"high": "10", "medium": "2"} and row["defaults"]["noise"]["high_share"] == "2"
    assert row["site"] == {"count": {"KG": {"high": "25", "medium": "5"}}}
    assert row["items"] == [{"item": "300120", "name": "Lemon", "unit": "EA", "noise": {"high_share": "1.5"}}]
    assert row["not_raised"]["total"] == 2
    assert {r["item"] for r in row["not_raised"]["rows"]} == {"300120", "400200"}


def test_a_hidden_gap_says_which_rule_hid_it_and_how_near_the_line_it_was():
    # 6.1% of the balance, hidden by the 10% rule below high: 0.61 of the way to the line
    judged = levels.judge_count(Decimal("62"), Decimal("66"), "EA")
    assert (judged.severity, judged.hidden_by) == (None, "noise.gap_share")
    assert judged.nearness == pytest.approx(0.606, abs=0.001)
    # 1.0% of 1,353 lemons, hidden by the 2% high rule: half way
    lemon = levels.judge_count(Decimal("1340"), Decimal("1353"), "EA")
    assert (lemon.hidden_by, round(lemon.nearness, 2)) == ("noise.high_share", 0.48)
    # 1.5 kg short, under the 2 units rule: 0.75
    small = levels.judge_count(Decimal("8.5"), Decimal("10"), "KG", levels.LevelRules(gap_share=Decimal("0.01")))
    assert (small.hidden_by, small.nearness) == ("noise.gap_units", 0.75)


def test_a_share_just_under_its_rule_shows_enough_decimals_not_to_read_as_equal():
    # 1.96% would round to 2.0%, which reads as if it met the 2% rule
    assert levels.judge_count(Decimal("98.04"), Decimal("100"), "KG", levels.LevelRules(
        count_limits={"KG": (Decimal("1"), Decimal("0.5"))})).reason == "Not raised: 1.96% of the balance, under 2%"


# ==================================================== 5. Codex review of PR #204


def test_the_high_share_rule_decides_only_high_so_raising_it_never_hides_a_medium_gap():
    strict = levels.LevelRules(high_share=Decimal("0.30"), sources={"noise.high_share": "site"})
    # 5 kg short of 25 kg (20%): under the 10 kg high limit, over the 2 kg medium limit and the 10% rule
    assert levels.judge_count(Decimal("20"), Decimal("25"), "KG", strict).severity == "medium"
    # 12 kg short of 60 kg (20%): big enough for high, but under the 30% high rule, so medium
    judged = levels.judge_count(Decimal("48"), Decimal("60"), "KG", strict)
    assert (judged.severity, judged.reason) == (
        "medium", "Medium: 10 kg or more, but under 30% of the balance for high (this site)")
    # with the defaults nothing moves: 13 lemons of 1,353 is still hidden by the 2% rule
    assert levels.judge_count(Decimal("1340"), Decimal("1353"), "EA").reason == "Not raised: 1.0% of the balance, under 2%"


async def test_a_long_item_number_and_location_are_kept_in_the_not_raised_list(people):
    from app.services.advisories import not_raised as hidden_store
    long_item, long_location = "9" * 60, "BAY-" + "X" * 80
    async with async_session() as db:
        written = await hidden_store.replace(db, CC, [hidden_store.Hidden(
            kind="count_gap", site_id="BRI", company=COMPANY, item=long_item, location=long_location,
            reason="Not raised: under 2 kg", nearness=0.5)], now=NOW)
        await db.commit()
    assert written == 1


async def test_the_not_raised_list_and_the_settings_belong_to_the_company_they_were_made_in(people):
    from app.services.advisories import not_raised as hidden_store
    async with async_session() as db:
        await hidden_store.replace(db, CC, [
            hidden_store.Hidden(kind="count_gap", site_id="BRI", company=COMPANY, item="104562", location="K04B",
                                reason="Not raised: under 2 kg", nearness=0.5),
            hidden_store.Hidden(kind="count_gap", site_id="BRI", company="999", item="555555", location="K04B",
                                reason="Not raised: under 2 kg", nearness=0.9)], now=NOW)
        db.add(StockLevelSetting(customer_code=CC, company="999", site_id="BRI", item_number=None,
                                 setting="release.high", value=Decimal("7"), updated_at=NOW))
        db.add(StockLevelSetting(customer_code=CC, company="999", site_id="BRI", item_number=None,
                                 setting="release.medium", value=Decimal("2"), updated_at=NOW))
        await db.commit()
    mirror = InMemoryMirrorWriter()
    async with async_session() as db:
        await level_mirror.mirror_customer(db, mirror, CC, now=NOW)
    import json
    row = json.loads(mirror.items[(f"EYE#{CC}", f"CO#{COMPANY}#SITE#BRI#LEVELS")].payload_json)
    assert [r["item"] for r in row["not_raised"]["rows"]] == ["104562"] and row["not_raised"]["total"] == 1
    assert row["site"] == {}


async def test_resetting_every_unit_of_a_sites_size_limits_names_each_unit(people):
    for unit, high, medium in (("KG", "25", "5"), ("CS", "4", "2")):
        await level_commands.run(_job("u-sup", "stock_levels_set", {
            "site_id": "BRI", "group": "count", "unit": unit, "values": {"high": high, "medium": medium}}),
            mirror=InMemoryMirrorWriter(), now=NOW)
    out = await level_commands.run(_job("u-sup", "stock_levels_reset", {"site_id": "BRI", "group": "count"}),
                                   mirror=InMemoryMirrorWriter(), now=NOW)
    assert out.text == "Brighton size limits back to the default (CS 2 cases and 1 case, EA 12 each and 4 each, KG 10 kg and 2 kg)"
    assert await _settings() == {}


async def test_a_not_raised_list_that_cannot_be_written_never_takes_the_advisory_run_down(counted, monkeypatch):
    from app.services.advisories import not_raised as hidden_store
    real = hidden_store.replace

    async def too_long(db, cc, hidden, **kwargs):
        # a real database refusal: an item longer than the column, as Codex reproduced with 33 characters
        return await real(db, cc, [hidden_store.Hidden(kind="count_gap", site_id="BRI", company=COMPANY,
                                                       item="9" * 300, location="K04B", reason="x", nearness=0.1)],
                          **kwargs)

    monkeypatch.setattr(runner.not_raised, "replace", too_long)
    found = await _run(monkeypatch)
    assert found["count:205001:M05A:BRI"][0] == "high"
    async with async_session() as db:
        switch = (await db.execute(select(AdvisoryAgent).where(AdvisoryAgent.customer_code == CC))).scalar_one()
    # the driver names the refusal DataError or DBAPIError depending on the version; either way it is kept
    assert switch.last_result["error"] is None and switch.last_result["not_raised_error"] in ("DataError", "DBAPIError")


# ==================================================== 6. Codex review of edge step 158


async def test_a_runs_not_raised_list_replaces_only_its_own_companys_rows(people):
    from app.services.advisories import not_raised as hidden_store
    other = hidden_store.Hidden(kind="count_gap", site_id="BRI", company="999", item="555555", location="K04B",
                                reason="Not raised: under 2 kg", nearness=0.9)
    mine = hidden_store.Hidden(kind="count_gap", site_id="BRI", company=COMPANY, item="104562", location="K04B",
                               reason="Not raised: under 2 kg", nearness=0.5)
    async with async_session() as db:
        await hidden_store.replace(db, CC, [other], now=NOW, company="999")
        await hidden_store.replace(db, CC, [mine], now=NOW, company=COMPANY)
        await hidden_store.replace(db, CC, [], now=NOW, company=COMPANY)
        await db.commit()
        rows = (await db.execute(select(StockNotRaised).where(StockNotRaised.customer_code == CC))).scalars()
        assert [(r.company, r.item_number) for r in rows] == [("999", "555555")]


def test_a_share_with_more_decimals_than_can_be_kept_is_refused_not_rounded():
    with pytest.raises(ValueError, match="at most 2 decimals"):
        levels.checked_values("noise", {"high_share": "2.005"}, unit=None, scope="site")
    assert levels.checked_values("noise", {"high_share": "2.05"}, unit=None, scope="site") == {
        "noise.high_share": Decimal("0.0205")}


def test_the_fewest_units_rule_decides_low_only_and_says_so():
    # 5 kg short of 25 kg with at least 8 units asked: still medium, as with 2 units, because the
    # rule keeps one-unit differences out of the low band and never hides a medium gap
    fewest = levels.LevelRules(gap_units=Decimal("8"), sources={"noise.gap_units": "site"})
    assert levels.judge_count(Decimal("20"), Decimal("25"), "KG", fewest).severity == "medium"
    assert levels.judge_count(Decimal("8.5"), Decimal("10"), "KG", fewest).reason == "Not raised: under 8 kg (this site)"
    assert level_commands.NOISE_WORDS["noise.gap_units"] == "fewest units for a low gap"


# ==================================================== 7. a closed scope judges nothing (owner, 15 Dec 2026)

CLOSED = "test_c336_closed"


async def test_a_stock_run_in_a_closed_scope_keeps_the_open_issues_and_the_not_raised_lists():
    from app.persistence.models.advisory import AdvisoryAgentRun
    from app.services.teams.sites import company_reader

    async def wipe():
        async with async_session() as db:
            for model in (Advisory, AdvisoryAgent, AdvisoryAgentRun, StockNotRaised):
                await db.execute(delete(model).where(model.customer_code == CLOSED))
            await db.execute(delete(Customer).where(Customer.customer_code == CLOSED))
            await db.commit()

    await wipe()
    try:
        async with async_session() as db:
            # a data space with no company enabled: its reader is closed and reads no row at all
            db.add(Customer(customer_code=CLOSED, display_name="Closed", timezone="Europe/London"))
            await db.flush()
            db.add(AdvisoryAgent(customer_code=CLOSED, agent="stock", enabled=True, cadence_seconds=900, updated_by="t"))
            db.add(Advisory(id=uuid.uuid4(), customer_code=CLOSED, agent="stock", dedup_key="count:1:A01A:BRI",
                            severity="high", title="Item 1 at A01A counted empty", status="open", site_id="BRI",
                            kind="count_gap", source={"kind": "count"}, opened_at=NOW, updated_at=NOW, last_seen_at=NOW))
            db.add(StockNotRaised(customer_code=CLOSED, company="701", site_id="BRI", kind="count_gap", item_number="2",
                                  location="A02A", figures={}, reason="Not raised: under 2 kg", nearness=0.5, judged_at=NOW))
            await db.commit()
        async with async_session() as db:
            switch = (await db.execute(select(AdvisoryAgent).where(AdvisoryAgent.customer_code == CLOSED))).scalar_one()
            async with company_reader(db, CLOSED) as reader:
                await runner.run_agent(db, CLOSED, switch, now=NOW, tz=TZ, reader=reader)
            await db.commit()
        async with async_session() as db:
            status = (await db.execute(select(Advisory.status).where(Advisory.customer_code == CLOSED))).scalar_one()
            hidden = (await db.execute(select(StockNotRaised).where(StockNotRaised.customer_code == CLOSED))).scalars().all()
            switch = (await db.execute(select(AdvisoryAgent).where(AdvisoryAgent.customer_code == CLOSED))).scalar_one()
        assert status == "open" and len(hidden) == 1
        assert switch.last_result["error"].startswith("skipped: ")
    finally:
        await wipe()


# ==================================================== 8. publishing and wording (Codex review, chunk 336d)


def test_a_share_that_rounds_to_its_rule_is_rounded_down_so_it_reads_below_it():
    assert levels.judge_count(Decimal("2940.001"), Decimal("3000"), "KG").reason == \
        "Not raised: 1.99% of the balance, under 2%"
    assert levels.judge_count(Decimal("1340"), Decimal("1353"), "EA").reason == "Not raised: 1.0% of the balance, under 2%"


async def test_a_save_publishes_only_its_own_sites_row(people):
    mirror = InMemoryMirrorWriter()
    await level_commands.run(_job("u-adm", "stock_levels_set", {
        "site_id": "LON", "group": "count", "unit": "KG", "values": {"high": "20", "medium": "4"}}), mirror=mirror, now=NOW)
    # under the company's key only: the shared key would mix companies' versions (chunk 336e)
    assert [sk for (_pk, sk) in mirror.items] == [f"CO#{COMPANY}#SITE#LON#LEVELS"]


async def test_an_older_snapshot_never_overwrites_a_save_made_while_it_was_built(people, monkeypatch):
    import json
    mirror = InMemoryMirrorWriter()
    real = level_mirror.site_payload
    saved = []

    async def save_midway(db, cc, site_id, settings, **kwargs):
        # the tick has read the settings; London is saved and published before the tick writes London
        if site_id == "LON" and not saved:
            saved.append(True)
            await level_commands.run(_job("u-adm", "stock_levels_set", {
                "site_id": "LON", "group": "count", "unit": "KG", "values": {"high": "20", "medium": "4"}}),
                mirror=mirror, now=datetime.now(timezone.utc))
        return await real(db, cc, site_id, settings, **kwargs)

    monkeypatch.setattr(level_mirror, "site_payload", save_midway)
    async with async_session() as db:
        written = await level_mirror.mirror_customer(db, mirror, CC)
    assert written == ["BRI"]
    row = json.loads(mirror.items[(f"EYE#{CC}", f"CO#{COMPANY}#SITE#LON#LEVELS")].payload_json)
    assert row["site"] == {"count": {"KG": {"high": "20", "medium": "4"}}}


# ==================================================== 9. versioned LEVELS rows (Codex review, chunk 336e)


async def test_the_mirror_refuses_a_row_older_than_the_one_it_holds():
    from app.services.teams.mirror import envelope

    def row(version: int, high: str):
        return envelope("site_levels", CC, site_id="LON", company_id=COMPANY, payload={"high": high},
                        as_of="", now=1000, source_version=version)

    mirror = InMemoryMirrorWriter()
    assert await mirror.put(row(2, "20")) is not False
    assert await mirror.put(row(1, "10")) is False            # an older snapshot is refused
    assert await mirror.put(row(2, "20")) is not False        # the same version is written again
    plain = envelope("site_home", CC, site_id="LON", payload={}, as_of="", now=1000)
    assert await mirror.put(plain) is not False and await mirror.put(plain) is not False  # unversioned rows as today
    import json
    assert json.loads(mirror.items[(f"EYE#{CC}", f"CO#{COMPANY}#SITE#LON#LEVELS")].payload_json) == {"high": "20"}


async def test_every_change_moves_its_sites_version_on(people):
    from app.services.advisories import level_settings
    for payload in ({"site_id": "LON", "group": "release", "values": {"high": "8", "medium": "3"}},
                    {"site_id": "LON", "group": "release"}):
        kind = "stock_levels_set" if "values" in payload else "stock_levels_reset"
        await level_commands.run(_job("u-adm", kind, payload), mirror=InMemoryMirrorWriter(), now=NOW)
    async with async_session() as db:
        assert await level_settings.versions_of(db, CC, COMPANY) == {"LON": 2}


async def test_a_tick_paused_after_its_reads_never_puts_an_older_row_back(people, monkeypatch):
    import json
    mirror = InMemoryMirrorWriter()
    real = level_mirror.write_company_row
    saved = []

    async def save_before_the_write(writer, tracker, row_type, cc, **kwargs):
        # the tick has read London and passed every check; London is saved and published, then the
        # tick's write goes out (the window Codex found after chunk 336d's recheck)
        if kwargs.get("site_id") == "LON" and not saved and tracker is TICK:
            saved.append(True)
            await level_commands.run(_job("u-adm", "stock_levels_set", {
                "site_id": "LON", "group": "count", "unit": "KG", "values": {"high": "20", "medium": "4"}}),
                mirror=mirror, now=datetime.now(timezone.utc))
        return await real(writer, tracker, row_type, cc, **kwargs)

    from app.services.teams.mirror import ChangeTracker
    TICK = ChangeTracker(max_age_seconds=3600)
    monkeypatch.setattr(level_mirror, "write_company_row", save_before_the_write)
    async with async_session() as db:
        written = await level_mirror.mirror_customer(db, mirror, CC, tracker=TICK)
    assert "LON" not in written
    row = json.loads(mirror.items[(f"EYE#{CC}", f"CO#{COMPANY}#SITE#LON#LEVELS")].payload_json)
    assert row["site"] == {"count": {"KG": {"high": "20", "medium": "4"}}}


async def test_a_company_switch_never_leaves_the_last_companys_levels_on_a_shared_row(people):
    # company 701 at version 8, then the space switches to 940 at version 1: each company's row is its
    # own, and no row without a company holds 701's numbers for 940 to be refused against (Codex review)
    mirror = InMemoryMirrorWriter()
    from app.services.teams.mirror import write_company_row
    for company, version, high in (("701", 8, "20"), ("940", 1, "10")):
        await write_company_row(mirror, None, level_mirror.ROW_TYPE, CC, site_id="LON", company=company,
                                payload={"high": high}, as_of="", now=1000, source_version=version,
                                with_plain=level_mirror.WITH_PLAIN)
    assert sorted(sk for (_pk, sk) in mirror.items) == ["CO#701#SITE#LON#LEVELS", "CO#940#SITE#LON#LEVELS"]


async def test_a_save_published_late_never_puts_back_a_not_raised_list_a_stock_run_replaced(people, monkeypatch):
    import json
    from app.services.advisories import level_settings, not_raised as hidden_store
    from app.services.teams.mirror import ChangeTracker
    mirror, tick = InMemoryMirrorWriter(), ChangeTracker(max_age_seconds=3600)
    real = level_mirror.write_company_row
    ran = []

    async def stock_run_first(writer, tracker, row_type, cc, **kwargs):
        # the save built London's row (old list); a stock run replaces the list and its tick publishes
        # before the save's write goes out (Codex review of chunk 336e)
        if tracker is None and kwargs.get("site_id") == "LON" and not ran:
            ran.append(True)
            async with async_session() as db:
                await hidden_store.replace(db, CC, [hidden_store.Hidden(
                    kind="count_gap", site_id="LON", company=COMPANY, item="777777", location="Z01A",
                    reason="Not raised: under 2 kg", nearness=0.4)], now=NOW, company=COMPANY)
                await level_settings.bump_versions(db, CC, COMPANY, ["BRI", "LON"], now=NOW)
                await db.commit()
                await level_mirror.mirror_customer(db, mirror, CC, tracker=tick)
        return await real(writer, tracker, row_type, cc, **kwargs)

    monkeypatch.setattr(level_mirror, "write_company_row", stock_run_first)
    await level_commands.run(_job("u-adm", "stock_levels_set", {
        "site_id": "LON", "group": "release", "values": {"high": "8", "medium": "3"}}), mirror=mirror, now=NOW)
    row = json.loads(mirror.items[(f"EYE#{CC}", f"CO#{COMPANY}#SITE#LON#LEVELS")].payload_json)
    assert [r["item"] for r in row["not_raised"]["rows"]] == ["777777"]


async def test_a_stock_run_moves_the_versions_on_only_when_a_list_was_replaced(counted, monkeypatch):
    from app.services.advisories import level_settings

    async def versions():
        # these runs read without a company reader, so the versions are kept under no company
        async with async_session() as db:
            return await level_settings.versions_of(db, CC, None)

    async def broken_read(_db, _spec, _customer):
        raise stock_agent.ReadProblem("settlement unavailable")

    await _run(monkeypatch)
    first = await versions()
    assert first and all(v == 1 for v in first.values())
    # both reads cut off: neither list is replaced, so no row needs rewriting and nothing moves on
    monkeypatch.setattr(stock_agent, "MAX_COUNT_LINES", 0)
    await _run(monkeypatch, broken_read)
    assert await versions() == first
    # a complete read that finds nothing hidden still replaces (clears) the lists: a change
    monkeypatch.setattr(stock_agent, "MAX_COUNT_LINES", 50_000)
    async with async_session() as db:
        await db.execute(delete(AnalyticsFact).where(AnalyticsFact.customer_code == CC))
        await db.commit()
    await _run(monkeypatch, _releases())
    assert await _hidden() == {} and all(v == 2 for v in (await versions()).values())


async def test_moving_many_sites_on_is_one_statement(people):
    from sqlalchemy import event
    from app.services.advisories import level_settings
    statements = []
    async with async_session() as db:
        sync_engine = db.get_bind()
        listener = lambda *args: statements.append(args[2])  # noqa: E731
        event.listen(sync_engine, "before_cursor_execute", listener)
        try:
            await level_settings.bump_versions(db, CC, COMPANY, ["BRI", "LON"], now=NOW)
        finally:
            event.remove(sync_engine, "before_cursor_execute", listener)
        await db.commit()
        assert len(statements) == 1
        assert await level_settings.versions_of(db, CC, COMPANY) == {"BRI": 1, "LON": 1}
