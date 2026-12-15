"""Chunk 185: the watchlist (stage D, step 14, backend half).

A person watches a delivery, a route, a location, a zone, a product or a measure. The tick reads
each kind's data once, keeps the live value, and writes one event per status change: the first
status after adding is silent, an upgrade lands at once, a downgrade settles, the day's resting
status never wakes anyone, a closed delivery ends its watch. Ten watches at most; the eleventh
answers with the quietest watches to swap; nothing outside the person's sites; the same thing
twice is one watch. The person's `USER#<id>#WATCHES` row and the customer's `WATCHABLES` row are
what the edge reads. Conditions ("when fill rate drops below") are watches now, not schedules.
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import delete, select

from app.config.database import async_session
from app.persistence.models.access import AuditEvent
from app.persistence.models.advisory import Advisory
from app.persistence.models.analytics_at_risk import AnalyticsAtRiskDelivery
from app.persistence.models.analytics_fact import AnalyticsFact
from app.persistence.models.analytics_lookup import AnalyticsLookupValue
from app.persistence.models.customer import Customer
from app.persistence.models.tenant_site import TenantSite
from app.persistence.models.watch import Watch, WatchEvent
from app.services.access import admin_commands as access_commands
from app.services.access.authorization import records
from app.services.access.people import users
from app.services.analytics_at_risk import RULE_VERSION
from app.services.teams import home_snapshot
from app.services.teams.commands import run_command
from app.services.teams.contracts import Command, QuestionJob
from app.services.teams.mirror import InMemoryMirrorWriter
from app.services.watchlist import commands, readers, registry, runner, search, store
from app.services.watchlist import mirror as watch_mirror

from tests.company_fixtures import COMPANY, enabled_company  # noqa: E402

CC = "test_c185"
TZ = ZoneInfo("Europe/London")
NOW = datetime(2026, 11, 13, 15, 10, tzinfo=timezone.utc)
SUPER = users.Actor.system("superadmin")


async def _wipe() -> None:
    async with async_session() as s:
        for model_ in (AnalyticsAtRiskDelivery, AnalyticsFact, AnalyticsLookupValue):
            await s.execute(delete(model_).where(model_.customer_code == CC))
        await s.execute(delete(Customer).where(Customer.customer_code == CC))
        await s.commit()
    home_snapshot._LATEST_FILL_RATES.clear()


@pytest.fixture(autouse=True)
async def _customer():
    await _wipe()
    async with async_session() as s:
        s.add(Customer(customer_code=CC, display_name="C185", timezone="Europe/London"))
        await s.flush()
        # a watch is checked inside the data space's enabled company (chunk 288), so it has one
        s.add(enabled_company(CC))
        s.add_all([TenantSite(customer_code=CC, site_id="BRI", name="Brighton", sort_order=1),
                   TenantSite(customer_code=CC, site_id="LON", name="London", sort_order=2)])
        await s.commit()
        await users.create_user(s, CC, "u-sup", actor=SUPER, now=NOW,
                                change=users.UserChange(display_name="Sam Super", role_code="supervisor", site_ids=("BRI",)))
        await users.create_user(s, CC, "u-ops", actor=SUPER, now=NOW,
                                change=users.UserChange(display_name="Olu Ops", role_code="ops_manager", all_sites=True))
        await s.commit()
    yield
    await _wipe()


def _at_risk(delivery: str, tier: str = "none", *, route="R14", customer="Hove Deli", warehouse="BRI",
             lines_expected=36, lines_picked=31, lines_confirmed=None, lines_short=0, status="open", outcome=None,
             days_ahead=0) -> AnalyticsAtRiskDelivery:
    departure = NOW + timedelta(hours=3, days=days_ahead)
    return AnalyticsAtRiskDelivery(
        customer_code=CC, delivery_number=delivery, departure_date=departure.astimezone(TZ).date(),
        departure_at=departure, route=route, customer_name=customer, warehouse=warehouse, company=COMPANY,
        tier=tier, max_tier=tier, first_flagged_at=NOW - timedelta(minutes=5), first_flagged_tier=tier,
        lines_expected=lines_expected, lines_confirmed=lines_picked if lines_confirmed is None else lines_confirmed,
        lines_picked=lines_picked, lines_short=lines_short, packages_created=3,
        packages_loaded=1, last_pick_at=NOW - timedelta(minutes=2), usual_ready_at=NOW + timedelta(hours=2),
        usual_ready_source="learned", status=status, outcome=outcome, rule_version=RULE_VERSION, last_evaluated_at=NOW)


def _pick(item: str, location: str, *, zero: bool = False, when: datetime = NOW) -> AnalyticsFact:
    return AnalyticsFact(
        id=uuid.uuid4(), customer_code=CC, source_transaction_id=uuid.uuid4(), source_started_at=when,
        source_version_hash=uuid.uuid4().hex[:8], revision=1, event_time=when, business_date=when.astimezone(TZ).date(),
        transaction_name="JIT and Shorts Pick", method="ConfirmPickLine", status="success",
        quantity_classification="attempt" if zero else "pick", warehouse="BRI", company=COMPANY, item_number=item,
        user_name="PICKER1",
        attributes={"FromLocation": location}, created_at=when)


def _count(item: str, location: str, counted: str, balance: str, when: datetime = NOW) -> AnalyticsFact:
    return AnalyticsFact(
        id=uuid.uuid4(), customer_code=CC, source_transaction_id=uuid.uuid4(), source_started_at=when,
        source_version_hash=uuid.uuid4().hex[:8], revision=1, event_time=when, business_date=when.astimezone(TZ).date(),
        transaction_name="Quick Stock Count", method="ReportCount", status="success", quantity_classification="pick",
        warehouse="BRI", company=COMPANY, item_number=item, user_name="PICKER1",
        attributes={"Location": location, "CountedQuantity": counted, "BalanceQuantity": balance}, created_at=when)


def _lookup(lookup: str, key: str, attribute: str, value: str) -> AnalyticsLookupValue:
    return AnalyticsLookupValue(customer_code=CC, lookup=lookup, key=key, attribute=attribute, value=value,
                                valid_from=NOW - timedelta(days=30), valid_to=None)


def _command(sender: str, kind: str, payload: dict, name: str = "Someone") -> QuestionJob:
    return QuestionJob(job_id=f"j-{uuid.uuid4()}", tenant_id="t", customer_code=CC, conversation_id="c",
                       sender_object_id=sender, sender_name=name, question=f"watch: {kind}", source="tab",
                       site_id="BRI", command=Command(kind=kind, by=name, payload=payload))


async def _record(db, object_id: str) -> records.AccessRecord:
    record = await records.access_record_for(db, CC, object_id)
    assert record is not None
    return record


async def _tick(now: datetime, mirror=None) -> dict:
    return await runner.sweep_once(mirror, only=[CC], now=now)


# ==================================================== 1. the rules

def test_the_pure_rules():
    assert registry.default_alert("product") == {"rule": "status_change"}
    assert registry.clean_alert("location", {"rule": "status_change", "count": "2"}) == {"rule": "status_change", "count": 2}
    with pytest.raises(ValueError, match="rule must be"):
        registry.clean_alert("delivery", {"rule": "below"})
    assert registry.delivery_status("closed", "none", "never_loaded") == "never_loaded"
    assert registry.route_status({"watch": 2}, 1) == "needs_look"
    assert registry.is_alert("route", {"rule": "tier_from", "tier": "at_risk"}, "on_track", "done", {"late_today": 1})
    assert not registry.is_alert("route", {"rule": "tier_from", "tier": "at_risk"}, "on_track", "done", {"late_today": 0})
    assert registry.level_of("below") == "high" and registry.status_text("needs_look") == "Needs a look"


# ==================================================== 2. adding, the limit, the swap, access

async def test_a_watch_is_added_once_within_the_persons_sites_and_the_eleventh_offers_a_swap():
    mirror = InMemoryMirrorWriter()
    async with async_session() as db:
        db.add_all([_at_risk("D-1"), _at_risk("D-2", route="R3", customer="Lewes Grocer", warehouse="LON")])
        db.add_all([_lookup("item description", f"10{n:04d}", "ItemDescription", f"Item {n}") for n in range(12)])
        await db.commit()
    # Step 1: the eye button adds a delivery with the default alert; the same tap again finds it
    outcome = await commands.run(_command("u-sup", "watch_add", {"kind": "delivery", "entity_id": "D-1", "via": "eye"}, "Sam"), mirror=mirror, now=NOW)
    assert outcome.text.startswith("Watching · D-1 · Hove Deli · Tells you if it is likely to leave short or late · 1 of 10 used at Brighton")
    receipt = outcome.blocks[0]
    assert receipt["type"] == "receipt" and receipt["undo"]["action"] == "stop" and receipt["undo_until"]
    watch_id = receipt["reference"]
    again = await commands.run(_command("u-sup", "watch_add", {"kind": "delivery", "entity_id": "D-1"}, "Sam"), mirror=mirror, now=NOW)
    assert again.text == "Already watching · D-1 · Hove Deli" and again.blocks[0]["reference"] == watch_id
    # Step 2: another site is refused in plain words; an unknown thing too
    with pytest.raises(access_commands.Refused, match="belongs to LON, and your access covers BRI only"):
        await commands.run(_command("u-sup", "watch_add", {"kind": "delivery", "entity_id": "D-2"}, "Sam"), mirror=mirror, now=NOW)
    with pytest.raises(access_commands.Refused, match="no open delivery D-9"):
        await commands.run(_command("u-sup", "watch_add", {"kind": "delivery", "entity_id": "D-9"}, "Sam"), mirror=mirror, now=NOW)
    # Step 3: nine products fill the list; the eleventh thing comes back as a choice of swaps
    for n in range(9):
        await commands.run(_command("u-sup", "watch_add", {"kind": "product", "entity_id": f"10{n:04d}"}, "Sam"), mirror=mirror, now=NOW + timedelta(minutes=n))
    full = await commands.run(_command("u-sup", "watch_add", {"kind": "product", "entity_id": "100011"}, "Sam"), mirror=mirror, now=NOW + timedelta(minutes=20))
    assert full.text == "Your watchlist is full at Brighton (10 of 10)"
    choice = full.blocks[0]
    assert choice["type"] == "choice" and choice["options"][-1]["label"] == "Never mind" and choice["options"][-1]["command"] is None
    assert choice["options"][0]["suggested"] and choice["options"][0]["command"]["kind"] == "watch_add"
    assert choice["options"][0]["command"]["payload"]["entity_id"] == "100011" and "swap_watch_id" in choice["options"][0]["command"]["payload"]
    assert len(choice["options"]) == 11  # ten watches, then Never mind
    # Step 4: the swap ends one and adds the other in one go; the row counts ten still
    swapped = await commands.run(_command("u-sup", "watch_add", choice["options"][0]["command"]["payload"], "Sam"), mirror=mirror, now=NOW + timedelta(minutes=21))
    assert swapped.text.startswith("Swapped · Watching · Item 11 · 100011")
    row = json.loads(mirror.items[(f"EYE#{CC}", "USER#u-sup#WATCHES")].payload_json)
    assert row["used"] == 10 and row["limit"] == 10
    assert any(w["entity_id"] == "100011" for w in row["watches"]) and not any(w["id"] == choice["options"][0]["id"] for w in row["watches"])
    async with async_session() as db:
        ended = await db.scalar(select(Watch).where(Watch.id == uuid.UUID(choice["options"][0]["id"])))
        assert ended.status == "ended" and ended.ended_reason == "swapped"
        actions = sorted(e.action for e in (await db.execute(select(AuditEvent).where(AuditEvent.customer_code == CC))).scalars()
                         if e.action.startswith("watch"))
        assert actions.count("watch_add") == 13  # 1 + 1 again + 9 + the full attempt + the swap
    # the queue routes watch commands here
    assert (await run_command(_command("u-sup", "watch_seen", {}, "Sam"))).text == "marked seen · 0 changes"


# ==================================================== 3. the tick: deliveries

async def test_a_delivery_watch_alerts_on_a_tier_change_once_settles_a_downgrade_and_ends_when_it_has_gone():
    mirror = InMemoryMirrorWriter()
    async with async_session() as db:
        db.add(_at_risk("D-1"))
        await db.commit()
    await commands.run(_command("u-sup", "watch_add", {"kind": "delivery", "entity_id": "D-1"}, "Sam"), mirror=mirror, now=NOW)
    # Step 1: the first check sets the status silently, no event
    assert await _tick(NOW + timedelta(seconds=5), mirror) == {CC: 0}
    async with async_session() as db:
        w = (await db.execute(select(Watch).where(Watch.customer_code == CC))).scalar_one()
        assert w.last_status == "on_track" and w.last_value["lines_picked"] == 31 and w.next_check_at == NOW + timedelta(seconds=65)
        assert w.last_summary.startswith("31 of 36 lines picked · leaves ")
    # Step 2: the worker flags it: one event, an alert; the same state again: nothing
    async with async_session() as db:
        row = (await db.execute(select(AnalyticsAtRiskDelivery).where(AnalyticsAtRiskDelivery.customer_code == CC))).scalar_one()
        row.tier, row.lines_short = "at_risk", 5
        await db.commit()
    assert await _tick(NOW + timedelta(minutes=2), mirror) == {CC: 1}
    assert await _tick(NOW + timedelta(minutes=4), mirror) == {CC: 0}
    row_payload = json.loads(mirror.items[(f"EYE#{CC}", "USER#u-sup#WATCHES")].payload_json)
    assert row_payload["unseen"] == 1 and row_payload["counts"] == {"needs_look": 1, "keep_an_eye": 0, "fine": 0}
    event = row_payload["events_today"][0]
    assert event["old_status"] == "on_track" and event["new_status"] == "at_risk" and event["is_alert"] and not event["seen"]
    assert row_payload["watches"][0]["status_text"] == "At risk" and row_payload["watches"][0]["level"] == "high"
    # Step 3: the tier eases: not an event until it has held for the settle time
    async with async_session() as db:
        row = (await db.execute(select(AnalyticsAtRiskDelivery).where(AnalyticsAtRiskDelivery.customer_code == CC))).scalar_one()
        row.tier = "watch"
        await db.commit()
    assert await _tick(NOW + timedelta(minutes=6), mirror) == {CC: 0}
    assert await _tick(NOW + timedelta(minutes=7), mirror) == {CC: 0}
    assert await _tick(NOW + timedelta(minutes=9), mirror) == {CC: 1}
    async with async_session() as db:
        events = (await db.execute(select(WatchEvent).where(WatchEvent.customer_code == CC).order_by(WatchEvent.seq))).scalars().all()
        assert [(e.old_status, e.new_status, e.is_alert) for e in events] == [("on_track", "at_risk", True), ("at_risk", "needs_look", False)]
    # Step 4: marked seen; then the van goes late: a last event and the watch ends, its place free
    assert (await commands.run(_command("u-sup", "watch_seen", {}, "Sam"), mirror=mirror, now=NOW + timedelta(minutes=10))).text == "marked seen · 2 changes"
    async with async_session() as db:
        row = (await db.execute(select(AnalyticsAtRiskDelivery).where(AnalyticsAtRiskDelivery.customer_code == CC))).scalar_one()
        row.status, row.outcome = "closed", "loaded_late"
        await db.commit()
    assert await _tick(NOW + timedelta(minutes=12), mirror) == {CC: 1}
    async with async_session() as db:
        w = (await db.execute(select(Watch).where(Watch.customer_code == CC))).scalar_one()
        assert w.status == "ended" and w.ended_reason == "delivered" and w.last_status == "gone_late"
    row_payload = json.loads(mirror.items[(f"EYE#{CC}", "USER#u-sup#WATCHES")].payload_json)
    assert row_payload["used"] == 0 and row_payload["unseen"] == 1 and row_payload["events_today"][0]["new_status"] == "gone_late"
    assert await _tick(NOW + timedelta(minutes=14), mirror) == {}


# ==================================================== 4. the tick: routes and measures

async def test_a_route_rolls_up_its_deliveries_and_a_measure_crosses_its_line_with_a_band():
    mirror = InMemoryMirrorWriter()
    async with async_session() as db:
        db.add_all([_at_risk("D-1", route="R14"), _at_risk("D-2", route="R14", customer="Brighton Bakes", lines_picked=10)])
        await db.commit()
    home_snapshot._LATEST_FILL_RATES[(CC, COMPANY, "BRI")] = {"fill_rate": 0.98, "as_of": NOW.isoformat(), "provisional": False, "expected": 400}
    await commands.run(_command("u-sup", "watch_add", {"kind": "route", "entity_id": "R14"}, "Sam"), mirror=mirror, now=NOW)
    measure = await commands.run(_command("u-sup", "watch_add", {"kind": "measure", "entity_id": "fill_rate:BRI", "alert": {"rule": "below", "level": 97}}, "Sam"), mirror=mirror, now=NOW)
    assert "Watching · Fill rate · Brighton · Tells you if it drops below 97%" in measure.text
    assert await _tick(NOW + timedelta(seconds=5), mirror) == {CC: 0}
    row_payload = json.loads(mirror.items[(f"EYE#{CC}", "USER#u-sup#WATCHES")].payload_json)
    by_kind = {w["kind"]: w for w in row_payload["watches"]}
    assert by_kind["route"]["status"] == "on_track" and by_kind["route"]["summary"].startswith("2 deliveries to go · 41 of 72 lines picked")
    assert by_kind["measure"]["status"] == "above" and by_kind["measure"]["summary"] == "98.0% · your line 97%"
    # Step 1: one delivery falls behind: the route is behind, one alert
    async with async_session() as db:
        row = (await db.execute(select(AnalyticsAtRiskDelivery).where(AnalyticsAtRiskDelivery.delivery_number == "D-2"))).scalar_one()
        row.tier = "left_behind"
        await db.commit()
    home_snapshot._LATEST_FILL_RATES[(CC, COMPANY, "BRI")]["fill_rate"] = 0.965
    assert await _tick(NOW + timedelta(minutes=2), mirror) == {CC: 2}
    # the route names what is flagged by its tier, never a vague "behind"
    row_payload = json.loads(mirror.items[(f"EYE#{CC}", "USER#u-sup#WATCHES")].payload_json)
    assert {w["kind"]: w for w in row_payload["watches"]}["route"]["summary"].startswith("2 deliveries to go · 1 left behind · 41 of 72 lines picked")
    # Step 2: the figure hovers back over the line but under the band: still below; over the band: above, a quiet event
    home_snapshot._LATEST_FILL_RATES[(CC, COMPANY, "BRI")]["fill_rate"] = 0.972
    assert await _tick(NOW + timedelta(minutes=4), mirror) == {CC: 0}
    home_snapshot._LATEST_FILL_RATES[(CC, COMPANY, "BRI")]["fill_rate"] = 0.976
    assert await _tick(NOW + timedelta(minutes=6), mirror) == {CC: 1}
    async with async_session() as db:
        events = (await db.execute(select(WatchEvent).where(WatchEvent.customer_code == CC).order_by(WatchEvent.at, WatchEvent.new_status))).scalars().all()
        assert sorted((e.new_status, e.is_alert) for e in events) == [("above", False), ("below", True), ("left_behind", True)]
    # the whole-customer measure needs every site; a supervisor of one site is refused
    with pytest.raises(access_commands.Refused, match="every site"):
        await commands.run(_command("u-sup", "watch_add", {"kind": "measure", "entity_id": "fill_rate:all"}, "Sam"), mirror=mirror, now=NOW)


# ==================================================== 5. the tick: products, locations, zones

async def test_products_locations_and_zones_read_todays_picks_and_the_latest_counts():
    mirror = InMemoryMirrorWriter()
    async with async_session() as db:
        db.add_all([_lookup("item description", "104568", "ItemDescription", "Ginger"),
                    _lookup("location", "A-12-03", "StockZone", "C"), _lookup("location", "A-12-04", "StockZone", "C"),
                    _lookup("location", "B-01-01", "StockZone", "D")])
        db.add_all([_pick("104568", "A-12-03", when=NOW - timedelta(hours=2)), _pick("104568", "A-12-03", when=NOW - timedelta(hours=1))])
        await db.commit()
    for kind, entity_id in (("product", "104568"), ("location", "A-12-03"), ("zone", "C")):
        await commands.run(_command("u-sup", "watch_add", {"kind": kind, "entity_id": entity_id}, "Sam"), mirror=mirror, now=NOW)
    assert await _tick(NOW + timedelta(seconds=5), mirror) == {CC: 0}
    row_payload = json.loads(mirror.items[(f"EYE#{CC}", "USER#u-sup#WATCHES")].payload_json)
    by_kind = {w["kind"]: w for w in row_payload["watches"]}
    assert by_kind["product"]["label"] == "Ginger · 104568" and by_kind["product"]["status"] == "picking"
    assert by_kind["location"]["status"] == "picking" and by_kind["zone"]["summary"] == "2 picks today across 2 locations"
    # Step 1: three picks find the location empty: the location and its zone alert; the product too
    async with async_session() as db:
        db.add_all([_pick("104568", "A-12-03", zero=True, when=NOW + timedelta(minutes=n)) for n in range(3)])
        await db.commit()
    assert await _tick(NOW + timedelta(minutes=6), mirror) == {CC: 3}
    row_payload = json.loads(mirror.items[(f"EYE#{CC}", "USER#u-sup#WATCHES")].payload_json)
    by_kind = {w["kind"]: w for w in row_payload["watches"]}
    assert by_kind["product"]["status"] == "zero_picked" and by_kind["location"]["status"] == "empty_picks"
    assert by_kind["zone"]["status"] == "empty_picks" and by_kind["zone"]["value"]["empty_locations"] == ["A-12-03"]
    assert row_payload["unseen"] == 3 and all(e["is_alert"] for e in row_payload["events_today"])
    # Step 2: a count says the slot is empty: the product reads counted empty, the location a disagreeing count; the same again: no event
    async with async_session() as db:
        db.add(_count("104568", "A-12-03", "0", "13.33", when=NOW + timedelta(minutes=7)))
        await db.commit()
    assert await _tick(NOW + timedelta(minutes=12), mirror) == {CC: 3}
    assert await _tick(NOW + timedelta(minutes=18), mirror) == {CC: 0}
    row_payload = json.loads(mirror.items[(f"EYE#{CC}", "USER#u-sup#WATCHES")].payload_json)
    by_kind = {w["kind"]: w for w in row_payload["watches"]}
    assert by_kind["product"]["status"] == "counted_empty" and by_kind["product"]["summary"].startswith("counted empty at A-12-03")
    assert by_kind["location"]["status"] == "count_variance"
    # Step 3: the next day starts quiet, silently (a count stands for 24 hours, as the stock agent reads it)
    tomorrow = NOW + timedelta(hours=25)
    assert await _tick(tomorrow, mirror) == {CC: 0}
    row_payload = json.loads(mirror.items[(f"EYE#{CC}", "USER#u-sup#WATCHES")].payload_json)
    assert {w["status"] for w in row_payload["watches"]} == {"no_activity", "quiet"} and row_payload["events_today"] == []


async def test_a_newer_london_count_at_the_same_location_code_never_hides_brightons_count():
    """Chunk 316: the latest count is kept per warehouse, so London's newer count of the same item
    at the same location code leaves Brighton's own latest count in place."""
    mirror = InMemoryMirrorWriter()
    london = _count("104568", "A-12-03", "20", "20", when=NOW - timedelta(minutes=10))
    london.warehouse = "LON"
    async with async_session() as db:
        db.add_all([_lookup("item description", "104568", "ItemDescription", "Ginger"),
                    _count("104568", "A-12-03", "0", "13.33", when=NOW - timedelta(minutes=40)), london])
        await db.commit()
        counts = await readers.latest_counts(db, CC, NOW - timedelta(hours=24))
    assert sorted((c["warehouse"], c["counted"]) for c in counts) == [("BRI", "0"), ("LON", "20")]
    await commands.run(_command("u-sup", "watch_add", {"kind": "product", "entity_id": "104568"}, "Sam"), mirror=mirror, now=NOW)
    await _tick(NOW + timedelta(seconds=5), mirror)
    row_payload = json.loads(mirror.items[(f"EYE#{CC}", "USER#u-sup#WATCHES")].payload_json)
    product = {w["kind"]: w for w in row_payload["watches"]}["product"]
    assert product["status"] == "counted_empty"
    assert product["summary"] == "counted empty at A-12-03 · counted 0 against 13.33 at A-12-03"


async def test_a_watch_the_round_could_not_assess_keeps_its_status_and_waits_one_cycle(monkeypatch):
    """Chunk 342: a capped count read assesses no stock watch (chunk 341); the watch keeps its
    warning, and is checked again one cadence later instead of on every tick."""
    mirror = InMemoryMirrorWriter()
    async with async_session() as db:
        db.add_all([_lookup("item description", "104562", "ItemDescription", "Garlic"),
                    _count("104562", "K04B", "0", "13", when=NOW - timedelta(minutes=10))])
        await db.commit()
    await commands.run(_command("u-sup", "watch_add", {"kind": "product", "entity_id": "104562"}, "Sam"),
                       mirror=mirror, now=NOW)
    await _tick(NOW + timedelta(seconds=5), mirror)

    async def capped(_db, _cc, _since):
        return runner.readers.stock_agent.StockRead(rows=[], is_complete=False)

    monkeypatch.setattr(readers, "count_read", capped)
    for minutes in (6, 12):
        tick = NOW + timedelta(minutes=minutes)
        await _tick(tick, mirror)
        async with async_session() as db:
            watch = (await db.execute(select(Watch).where(Watch.customer_code == CC))).scalar_one()
        assert watch.last_status == "counted_empty"
        assert watch.last_checked_at == NOW + timedelta(seconds=5)
        assert watch.next_check_at == tick + store.cadence_of("product")


# ==================================================== 6. stop and undo, the alert, Not now, the rows

async def test_stop_undo_change_alert_not_now_and_the_rows_the_edge_reads():
    mirror = InMemoryMirrorWriter()
    async with async_session() as db:
        db.add(_at_risk("D-1"))
        db.add(Advisory(id=uuid.uuid4(), customer_code=CC, agent="stock", dedup_key="count:I9:A-01", severity="high",
                        title="Item I9 at A-01 counted empty, system has 4", status="open", site_id="BRI",
                        source={"kind": "count", "item": "I9", "location": "A-01"}, opened_at=NOW, updated_at=NOW, last_seen_at=NOW))
        db.add(_lookup("item description", "I9", "ItemDescription", "Nutmeg"))
        await db.commit()
    added = await commands.run(_command("u-sup", "watch_add", {"kind": "delivery", "entity_id": "D-1"}, "Sam"), mirror=mirror, now=NOW)
    watch_id = added.blocks[0]["reference"]
    # Step 1: the alert changes with an undo back to the old one
    changed = await commands.run(_command("u-sup", "watch_update", {"watch_id": watch_id, "alert": {"rule": "tier_from", "tier": "watch"}}, "Sam"), mirror=mirror, now=NOW)
    assert changed.text == "Alert changed · D-1 · Hove Deli · Tells you if it needs a look, or is likely to leave short or late"
    assert changed.blocks[0]["undo"]["alert"] == {"rule": "tier_from", "tier": "at_risk"}
    # Step 2: stopped, then undone within the window; too late, refused
    stopped = await commands.run(_command("u-sup", "watch_stop", {"watch_id": watch_id}, "Sam"), mirror=mirror, now=NOW + timedelta(minutes=1))
    assert stopped.text == "Stopped watching · D-1 · Hove Deli" and stopped.blocks[0]["undo"]["action"] == "resume"
    assert json.loads(mirror.items[(f"EYE#{CC}", "USER#u-sup#WATCHES")].payload_json)["used"] == 0
    resumed = await commands.run(_command("u-sup", "watch_update", {"watch_id": watch_id, "action": "resume", "via": "undo"}, "Sam"), mirror=mirror, now=NOW + timedelta(minutes=2))
    assert resumed.text == "Watching again · D-1 · Hove Deli"
    await commands.run(_command("u-sup", "watch_stop", {"watch_id": watch_id}, "Sam"), mirror=mirror, now=NOW + timedelta(minutes=3))
    with pytest.raises(access_commands.Refused, match="undo window has passed"):
        await commands.run(_command("u-sup", "watch_update", {"watch_id": watch_id, "action": "resume"}, "Sam"), mirror=mirror, now=NOW + timedelta(minutes=30))
    with pytest.raises(access_commands.Refused, match="not yours"):
        await commands.run(_command("u-ops", "watch_stop", {"watch_id": watch_id}, "Olu"), mirror=mirror, now=NOW)
    # Step 3: the Suggested box offers the HIGH advisory's item; Not now hides it for a day
    row_payload = json.loads(mirror.items[(f"EYE#{CC}", "USER#u-sup#WATCHES")].payload_json)
    assert row_payload["suggestion"]["kind"] == "product" and row_payload["suggestion"]["entity_id"] == "I9"
    await commands.run(_command("u-sup", "watch_not_now", {"kind": "product", "entity_id": "I9"}, "Sam"), mirror=mirror, now=NOW)
    assert json.loads(mirror.items[(f"EYE#{CC}", "USER#u-sup#WATCHES")].payload_json)["suggestion"] is None
    async with async_session() as db:
        assert await store.is_not_now(db, CC, "u-sup", "product", "I9", now=NOW + timedelta(hours=23))
        assert not await store.is_not_now(db, CC, "u-sup", "product", "I9", now=NOW + timedelta(hours=25))
        # Step 4: the WATCHABLES row lists what can be watched, with the site that decides who may
        watchables = await watch_mirror.watchables_payload(db, CC, now=NOW)
        assert [d["entity_id"] for d in watchables["deliveries"]] == ["D-1"] and watchables["deliveries"][0]["site_id"] == "BRI"
        assert watchables["routes"][0] == {"entity_id": "R14", "label": "Route R14", "detail": "1 delivery to go · 31 of 36 lines picked", "site_id": "BRI", "site_ids": ["BRI"]}
        assert [m["entity_id"] for m in watchables["measures"]] == ["fill_rate:BRI", "fill_rate:LON"]
        assert watchables["products"] == [{"entity_id": "I9", "label": "Nutmeg · I9", "detail": "", "site_id": None}]
        # the search finds things by their words, within the person's sites
        record = await _record(db, "u-sup")
        found = await search.find(db, CC, record, "hove", tz=TZ)
        assert [(c.kind, c.entity_id) for c in found] == [("delivery", "D-1")]
        assert [(c.kind, c.entity_id) for c in await search.find(db, CC, record, "route 14", tz=TZ)] == [("route", "R14")]
        assert [(c.kind, c.entity_id) for c in await search.find(db, CC, record, "nutm", tz=TZ)] == [("product", "I9")]
        assert [c.entity_id for c in await search.find(db, CC, record, "fill rate", tz=TZ)] == ["fill_rate:BRI"]
    # the sweep writes the WATCHABLES row and every row with a watch or an event today; this person
    # stopped theirs and had no change, so only the customer's row is written
    sweep = InMemoryMirrorWriter()
    assert await watch_mirror.sweep_once(sweep, only=[CC], now=NOW) == {CC: 1}
    # the row under the company's key, and under the old key as the way back (chunk 288)
    assert {k[1] for k in sweep.items} == {"WATCHABLES", f"CO#{COMPANY}#WATCHABLES"}
    await commands.run(_command("u-ops", "watch_add", {"kind": "delivery", "entity_id": "D-1"}, "Olu"), mirror=mirror, now=NOW)
    assert await watch_mirror.sweep_once(sweep, only=[CC], now=NOW) == {CC: 2}  # no tracker: both rows written
    assert {k[1] for k in sweep.items} == {"WATCHABLES", f"CO#{COMPANY}#WATCHABLES", "USER#u-ops#WATCHES"}


async def test_a_delivery_without_an_expected_count_is_worded_from_its_confirmed_lines():
    # every live row has lines_expected NULL (the WMS release never states it); the words come
    # from the confirmed lines, as the Home board does, never "of 0"
    mirror_ = InMemoryMirrorWriter()
    async with async_session() as db:
        db.add_all([_at_risk("D-1", lines_expected=None, lines_confirmed=8, lines_picked=7, lines_short=1),
                    _at_risk("D-2", route="R14", lines_expected=None, lines_confirmed=1, lines_picked=1),
                    _at_risk("D-3", route="R21", customer="Lewes Grocer", lines_expected=None, lines_confirmed=5, lines_picked=0, days_ahead=1)])
        await db.commit()
        added = await commands.run(_command("u-sup", "watch_add", {"kind": "delivery", "entity_id": "D-1"}, "Sam"), mirror=mirror_, now=NOW)
        assert "Watching · D-1 · Hove Deli" in added.text
        await commands.run(_command("u-sup", "watch_add", {"kind": "route", "entity_id": "R14"}, "Sam"), mirror=mirror_, now=NOW)
    assert await _tick(NOW + timedelta(seconds=5), mirror_) == {CC: 0}
    row_payload = json.loads(mirror_.items[(f"EYE#{CC}", "USER#u-sup#WATCHES")].payload_json)
    by_kind = {w["kind"]: w for w in row_payload["watches"]}
    assert by_kind["delivery"]["summary"] == "7 of 8 lines picked · 1 short · leaves 18:10 on Route R14"
    assert by_kind["delivery"]["value"]["lines_expected"] is None and by_kind["delivery"]["value"]["lines_total"] == 8
    # the route shows its short lines and says which day the next van leaves
    assert by_kind["route"]["summary"] == "2 deliveries to go · 8 of 9 lines picked · 1 short · next leaves 18:10"
    assert by_kind["route"]["value"]["lines_total"] == 9
    async with async_session() as db:
        watchables = await watch_mirror.watchables_payload(db, CC, now=NOW)
        details = {d["entity_id"]: d["detail"] for d in watchables["deliveries"]}
        assert details["D-1"] == "7 of 8 lines picked · 1 short · leaves 18:10"
        assert details["D-3"] == "0 of 5 lines picked · leaves tomorrow 18:10"
        routes = {r["entity_id"]: r["detail"] for r in watchables["routes"]}
        assert routes["R14"] == "2 deliveries to go · 8 of 9 lines picked · 1 short" and routes["R21"] == "1 delivery to go · 0 of 5 lines picked"
    assert registry.route_words(3, {"none": 1, "watch": 1, "at_risk": 1}) == "3 deliveries to go · 1 at risk · 1 needs a look"
    assert registry.when_words("2026-11-16T11:30:00+00:00", NOW, TZ) == "Mon 16 Nov 11:30"
    assert registry.lines_words(1, None, 0) == "1 line picked" and registry.lines_words(3, None, None, short=2) == "3 lines picked · 2 short"


async def test_a_watch_ends_quietly_when_its_time_is_up_or_the_person_lost_the_site():
    mirror = InMemoryMirrorWriter()
    async with async_session() as db:
        db.add(_at_risk("D-1"))
        await db.commit()
    await commands.run(_command("u-sup", "watch_add", {"kind": "delivery", "entity_id": "D-1", "until": "end_of_day"}, "Sam"), mirror=mirror, now=NOW)
    await commands.run(_command("u-sup", "watch_add", {"kind": "route", "entity_id": "R14"}, "Sam"), mirror=mirror, now=NOW)
    assert await _tick(NOW + timedelta(seconds=5), mirror) == {CC: 0}
    async with async_session() as db:
        await users.update_user(db, CC, "u-sup", actor=SUPER, now=NOW, change=users.UserChange(site_ids=("LON",)))
        await db.commit()
    assert await _tick(NOW + timedelta(hours=12), mirror) == {CC: 0}
    async with async_session() as db:
        reasons = sorted((w.kind, w.ended_reason) for w in (await db.execute(select(Watch).where(Watch.customer_code == CC))).scalars())
        assert reasons == [("delivery", "access"), ("route", "access")]


# ==================================================== 7. chunk 313: watches are kept per site

def _site_command(sender: str, kind: str, payload: dict, *, site_id: str | None, name: str = "Olu") -> QuestionJob:
    return QuestionJob(job_id=f"j-{uuid.uuid4()}", tenant_id="t", customer_code=CC, conversation_id="c",
                       sender_object_id=sender, sender_name=name, question=f"watch: {kind}", source="tab",
                       site_id=site_id, command=Command(kind=kind, by=name, payload=payload))


def _pick_at(item: str, location: str, warehouse: str, *, zero: bool = False, when: datetime = NOW) -> AnalyticsFact:
    fact = _pick(item, location, zero=zero, when=when)
    fact.warehouse = warehouse
    return fact


def _old_watch(owner: str, kind: str, entity_id: str, label: str) -> Watch:
    """A watch stored before chunk 313: a product, location or zone with no site."""
    return Watch(customer_code=CC, owner_object_id=owner, owner_name="Olu", company=COMPANY, kind=kind,
                 entity_id=entity_id, entity_ref={}, label=label, site_id=None, alert={"rule": "status_change"},
                 status="active", next_check_at=NOW, created_via="tab", created_at=NOW - timedelta(days=3),
                 updated_at=NOW - timedelta(days=3))


async def test_the_same_product_is_watched_at_brighton_and_at_london_and_ten_places_are_per_site():
    mirror = InMemoryMirrorWriter()
    async with async_session() as db:
        db.add_all([_lookup("item description", "33330", "ItemDescription", "Penne")]
                   + [_lookup("item description", f"5{n:04d}", "ItemDescription", f"Item {n}") for n in range(10)])
        await db.commit()
    # Step 1: SKU 33330 watched from the Brighton view, then from the London view: two watches
    bri = await commands.run(_site_command("u-ops", "watch_add", {"kind": "product", "entity_id": "33330", "site_id": "BRI"},
                                           site_id="BRI"), mirror=mirror, now=NOW)
    assert bri.text.startswith("Watching · Penne · 33330 · ") and bri.text.endswith("1 of 10 used at Brighton")
    lon = await commands.run(_site_command("u-ops", "watch_add", {"kind": "product", "entity_id": "33330"}, site_id="LON"),
                             mirror=mirror, now=NOW)
    assert lon.text.endswith("1 of 10 used at London") and lon.blocks[0]["reference"] != bri.blocks[0]["reference"]
    again = await commands.run(_site_command("u-ops", "watch_add", {"kind": "product", "entity_id": "33330", "site_id": "BRI"},
                                             site_id="LON"), mirror=mirror, now=NOW)
    assert again.text == "Already watching · Penne · 33330" and again.blocks[0]["reference"] == bri.blocks[0]["reference"]
    async with async_session() as db:
        rows = (await db.execute(select(Watch).where(Watch.customer_code == CC, Watch.status == "active"))).scalars().all()
        assert sorted(w.site_id for w in rows) == ["BRI", "LON"]
    # Step 2: All sites names no single site, so a product is refused with words that say what to do
    with pytest.raises(access_commands.Refused, match="pick a site"):
        await commands.run(_site_command("u-ops", "watch_add", {"kind": "product", "entity_id": "50001"}, site_id="all"),
                           mirror=mirror, now=NOW)
    with pytest.raises(access_commands.Refused, match="pick a site"):
        await commands.run(_site_command("u-ops", "watch_add", {"kind": "product", "entity_id": "50001"}, site_id=None),
                           mirror=mirror, now=NOW)
    # a page that sends no site still works for someone with one site: it is theirs
    sam = await commands.run(_site_command("u-sup", "watch_add", {"kind": "product", "entity_id": "50001"}, site_id=None,
                                           name="Sam"), mirror=mirror, now=NOW)
    assert sam.text.endswith("1 of 10 used at Brighton")
    with pytest.raises(access_commands.Refused, match="belongs to LON"):
        await commands.run(_site_command("u-sup", "watch_add", {"kind": "product", "entity_id": "50002", "site_id": "LON"},
                                         site_id="LON", name="Sam"), mirror=mirror, now=NOW)
    # Step 3: Brighton fills its ten; the eleventh at Brighton offers only Brighton's to swap
    for n in range(9):
        await commands.run(_site_command("u-ops", "watch_add", {"kind": "product", "entity_id": f"5{n:04d}", "site_id": "BRI"},
                                         site_id="BRI"), mirror=mirror, now=NOW + timedelta(minutes=n))
    full = await commands.run(_site_command("u-ops", "watch_add", {"kind": "product", "entity_id": "50009", "site_id": "BRI"},
                                            site_id="BRI"), mirror=mirror, now=NOW + timedelta(minutes=20))
    assert full.text == "Your watchlist is full at Brighton (10 of 10)"
    choice = full.blocks[0]
    assert len(choice["options"]) == 11 and choice["options"][0]["command"]["payload"]["site_id"] == "BRI"
    assert lon.blocks[0]["reference"] not in {o["id"] for o in choice["options"]}
    # London still has nine places free
    more = await commands.run(_site_command("u-ops", "watch_add", {"kind": "product", "entity_id": "50009", "site_id": "LON"},
                                            site_id="LON"), mirror=mirror, now=NOW + timedelta(minutes=21))
    assert more.text.endswith("2 of 10 used at London")
    row = json.loads(mirror.items[(f"EYE#{CC}", "USER#u-ops#WATCHES")].payload_json)
    assert row["used_by_site"] == {"BRI": 10, "LON": 2} and row["used"] == 12


async def test_an_old_watch_with_no_site_counts_at_every_site_and_shows_in_every_view():
    mirror = InMemoryMirrorWriter()
    async with async_session() as db:
        db.add_all([_lookup("item description", "40001", "ItemDescription", "Rigatoni")]
                   + [_lookup("item description", f"5{n:04d}", "ItemDescription", f"Item {n}") for n in range(10)])
        db.add(_old_watch("u-ops", "product", "40001", "Rigatoni · 40001"))
        await db.commit()
    # Step 1: the old watch is never given a site; the same item can be added for Brighton beside it
    added = await commands.run(_site_command("u-ops", "watch_add", {"kind": "product", "entity_id": "40001", "site_id": "BRI"},
                                             site_id="BRI"), mirror=mirror, now=NOW)
    assert added.text.startswith("Watching · Rigatoni · 40001") and added.text.endswith("2 of 10 used at Brighton")
    # Step 2: the old watch takes a place at London too: nine more fill London
    for n in range(9):
        await commands.run(_site_command("u-ops", "watch_add", {"kind": "product", "entity_id": f"5{n:04d}", "site_id": "LON"},
                                         site_id="LON"), mirror=mirror, now=NOW + timedelta(minutes=n))
    full = await commands.run(_site_command("u-ops", "watch_add", {"kind": "product", "entity_id": "50009", "site_id": "LON"},
                                            site_id="LON"), mirror=mirror, now=NOW + timedelta(minutes=20))
    assert full.text == "Your watchlist is full at London (10 of 10)"
    async with async_session() as db:
        london = await watch_mirror.user_payload(db, CC, "u-ops", now=NOW, view_site="LON")
        assert [w["entity_id"] for w in london["watches"] if w["needs_site"]] == ["40001"]
        assert {w["entity_id"] for w in london["watches"]} == {"40001"} | {f"5{n:04d}" for n in range(9)}
        brighton = await watch_mirror.user_payload(db, CC, "u-ops", now=NOW, view_site="BRI")
        assert sorted((w["entity_id"], w["site_id"] or "") for w in brighton["watches"]) == [("40001", ""), ("40001", "BRI")]
        assert brighton["used"] == 2 and london["used"] == 10
        old = await db.scalar(select(Watch).where(Watch.customer_code == CC, Watch.created_via == "tab",
                                                  Watch.entity_id == "40001", Watch.site_id.is_(None)))
        assert old is not None and old.status == "active"


async def test_brighton_view_reads_and_evaluates_only_brighton_watches_and_marks_seen_per_view():
    mirror = InMemoryMirrorWriter()
    async with async_session() as db:
        db.add_all([_lookup("item description", "33330", "ItemDescription", "Penne"),
                    _lookup("item description", "40001", "ItemDescription", "Rigatoni")])
        db.add_all([_pick_at("33330", "A-01", "BRI", when=NOW - timedelta(hours=2)),
                    _pick_at("33330", "A-01", "BRI", when=NOW - timedelta(hours=1))]
                   + [_pick_at("33330", "L-09", "LON", when=NOW - timedelta(minutes=50 - n)) for n in range(5)])
        db.add(_old_watch("u-ops", "product", "40001", "Rigatoni · 40001"))
        await db.commit()
    home_snapshot._LATEST_FILL_RATES[(CC, COMPANY, "all")] = {"fill_rate": 0.98, "as_of": NOW.isoformat(), "provisional": False, "expected": 900}
    for site in ("BRI", "LON"):
        await commands.run(_site_command("u-ops", "watch_add", {"kind": "product", "entity_id": "33330", "site_id": site},
                                         site_id=site), mirror=mirror, now=NOW)
    await commands.run(_site_command("u-ops", "watch_add", {"kind": "measure", "entity_id": "fill_rate:all"}, site_id="all"),
                       mirror=mirror, now=NOW)
    # Step 1: each site's watch reads its own warehouse's picks, never the sum of both
    assert await _tick(NOW + timedelta(seconds=5), mirror) == {CC: 0}
    async with async_session() as db:
        by_site = {w.site_id: w for w in (await db.execute(select(Watch).where(
            Watch.customer_code == CC, Watch.kind == "product", Watch.entity_id == "33330"))).scalars()}
        assert by_site["BRI"].last_summary == "2 picks today" and by_site["LON"].last_summary == "5 picks today"
    # Step 2: zero picks at London move only the London watch; its event carries the site and company
    async with async_session() as db:
        db.add_all([_pick_at("33330", "L-09", "LON", zero=True, when=NOW + timedelta(minutes=n)) for n in range(2)])
        await db.commit()
    assert await _tick(NOW + timedelta(minutes=6), mirror) == {CC: 1}
    async with async_session() as db:
        event = (await db.execute(select(WatchEvent).where(WatchEvent.customer_code == CC))).scalar_one()
        assert event.site_id == "LON" and event.company == COMPANY
        # Step 3: the Brighton view: Brighton's watch and the old no-site one, no London event
        brighton = await watch_mirror.user_payload(db, CC, "u-ops", now=NOW + timedelta(minutes=7), view_site="BRI")
        assert sorted((w["entity_id"], w["site_id"], w["needs_site"]) for w in brighton["watches"]) == [
            ("33330", "BRI", False), ("40001", None, True)]
        assert brighton["events_today"] == [] and brighton["unseen"] == 0
        # All sites: everything, the whole-customer fill rate included, and the London change
        everything = await watch_mirror.user_payload(db, CC, "u-ops", now=NOW + timedelta(minutes=7))
        assert len(everything["watches"]) == 4 and everything["unseen"] == 1
        assert [e["site_ids"] for e in everything["events_today"]] == [["LON"]]
        assert {w["entity_id"]: w["all_sites"] for w in everything["watches"]}["fill_rate:all"] is True
        assert everything["used_by_site"] == {"BRI": 2, "LON": 2} and everything["unseen_by_site"] == {"BRI": 0, "LON": 1}
    # Step 4: marking Brighton seen leaves London's change unseen; London's then clears it
    seen_bri = await commands.run(_site_command("u-ops", "watch_seen", {"site_id": "BRI"}, site_id="BRI"), mirror=mirror,
                                  now=NOW + timedelta(minutes=8))
    assert seen_bri.text == "marked seen · 0 changes"
    seen_lon = await commands.run(_site_command("u-ops", "watch_seen", {}, site_id="LON"), mirror=mirror, now=NOW + timedelta(minutes=8))
    assert seen_lon.text == "marked seen · 1 change"
    row = json.loads(mirror.items[(f"EYE#{CC}", "USER#u-ops#WATCHES")].payload_json)
    assert row["unseen_by_site"] == {"BRI": 0, "LON": 0}
    assert sorted(w["site_ids"] for w in row["watches"] if w["entity_id"] == "33330") == [["BRI"], ["LON"]]


async def test_a_suggestion_follows_the_view_and_a_product_watched_at_london_is_still_suggested_at_brighton():
    async with async_session() as db:
        db.add_all([_lookup("item description", "33330", "ItemDescription", "Penne")])
        db.add(Advisory(id=uuid.uuid4(), customer_code=CC, agent="stock", dedup_key="count:33330:A-01", severity="high",
                        title="Item 33330 at A-01 counted empty", status="open", site_id="BRI",
                        source={"kind": "count", "item": "33330", "location": "A-01"}, opened_at=NOW, updated_at=NOW, last_seen_at=NOW))
        await db.commit()
    mirror = InMemoryMirrorWriter()
    await commands.run(_site_command("u-ops", "watch_add", {"kind": "product", "entity_id": "33330", "site_id": "LON"},
                                     site_id="LON"), mirror=mirror, now=NOW)
    async with async_session() as db:
        brighton = await watch_mirror.user_payload(db, CC, "u-ops", now=NOW, view_site="BRI")
        assert brighton["suggestion"]["entity_id"] == "33330" and brighton["suggestion"]["site_id"] == "BRI"
        london = await watch_mirror.user_payload(db, CC, "u-ops", now=NOW, view_site="LON")
        assert london["suggestion"] is None
    row = json.loads(mirror.items[(f"EYE#{CC}", "USER#u-ops#WATCHES")].payload_json)
    assert row["suggestions_by_site"]["BRI"]["entity_id"] == "33330" and row["suggestions_by_site"]["LON"] is None


async def test_the_tick_ends_a_route_across_two_sites_and_the_all_sites_fill_rate_once_a_site_is_lost():
    mirror = InMemoryMirrorWriter()
    async with async_session() as db:
        db.add_all([_at_risk("D-1", route="R7"), _at_risk("D-2", route="R7", customer="Lewes Grocer", warehouse="LON")])
        await db.commit()
    home_snapshot._LATEST_FILL_RATES[(CC, COMPANY, "all")] = {"fill_rate": 0.98, "as_of": NOW.isoformat(), "provisional": False, "expected": 900}
    await commands.run(_site_command("u-ops", "watch_add", {"kind": "route", "entity_id": "R7"}, site_id="all"), mirror=mirror, now=NOW)
    await commands.run(_site_command("u-ops", "watch_add", {"kind": "measure", "entity_id": "fill_rate:all"}, site_id="all"),
                       mirror=mirror, now=NOW)
    assert await _tick(NOW + timedelta(seconds=5), mirror) == {CC: 0}
    async with async_session() as db:
        assert {w.kind: w.status for w in (await db.execute(select(Watch).where(Watch.customer_code == CC))).scalars()} == {
            "route": "active", "measure": "active"}
        await users.update_user(db, CC, "u-ops", actor=SUPER, now=NOW,
                                change=users.UserChange(all_sites=False, site_ids=("BRI",)))
        await db.commit()
    await _tick(NOW + timedelta(hours=1), mirror)
    async with async_session() as db:
        ended = sorted((w.kind, w.ended_reason) for w in (await db.execute(select(Watch).where(Watch.customer_code == CC))).scalars())
        assert ended == [("measure", "access"), ("route", "access")]


async def test_a_route_watch_saved_for_brighton_never_sums_a_london_delivery_on_the_same_route():
    """Chunk 315: a route watch reads only the warehouses (and company) it was saved with."""
    mirror = InMemoryMirrorWriter()
    async with async_session() as db:
        db.add(_at_risk("D-1", route="R14"))
        await db.commit()
    await commands.run(_command("u-sup", "watch_add", {"kind": "route", "entity_id": "R14"}, "Sam"), mirror=mirror, now=NOW)
    async with async_session() as db:
        watch = (await db.execute(select(Watch).where(Watch.customer_code == CC, Watch.kind == "route"))).scalar_one()
        assert watch.entity_ref["warehouses"] == ["BRI"]
    assert await _tick(NOW + timedelta(seconds=5), mirror) == {CC: 0}
    # Step 1: London starts a delivery on its own R14 that is left behind, and one already gone
    # late today; neither is Brighton's, so the Brighton watch keeps its numbers and stays quiet
    async with async_session() as db:
        db.add_all([_at_risk("D-L1", "left_behind", route="R14", customer="Camden Deli", warehouse="LON", lines_picked=2),
                    _at_risk("D-L2", route="R14", customer="Soho Deli", warehouse="LON", status="closed",
                             outcome="loaded_late")])
        await db.commit()
    assert await _tick(NOW + timedelta(minutes=2), mirror) == {CC: 0}
    async with async_session() as db:
        watch = (await db.execute(select(Watch).where(Watch.customer_code == CC, Watch.kind == "route"))).scalar_one()
        assert watch.last_status == "on_track"
        assert watch.last_value["open"] == 1 and watch.last_value["lines_picked"] == 31
        assert watch.last_value["closed_today"] == 0 and watch.last_value["late_today"] == 0
    row_payload = json.loads(mirror.items[(f"EYE#{CC}", "USER#u-sup#WATCHES")].payload_json)
    route = {w["kind"]: w for w in row_payload["watches"]}["route"]
    assert route["summary"].startswith("1 delivery to go · 31 of 36 lines picked")


# ==================================================== 8. chunk 318: a route watch needs a verified warehouse

async def test_a_route_with_only_closed_deliveries_is_placed_at_their_warehouse_and_checked_against_access():
    """Chunk 318: a route whose deliveries all left today still names its warehouse, so a
    Brighton Supervisor cannot watch London's route and the all-sites manager's watch keeps LON."""
    mirror = InMemoryMirrorWriter()
    closed = [_at_risk("D-L1", route="R21", customer="Camden Deli", warehouse="LON", status="closed",
                       outcome="loaded_in_time"),
              _at_risk("D-X1", route="R30", customer="Nowhere Deli", warehouse=None, status="closed",
                       outcome="loaded_in_time")]
    for row in closed:
        # adding a watch counts what closed on the wall clock's today, not the test's NOW
        row.departure_date = datetime.now(TZ).date()
    async with async_session() as db:
        db.add_all(closed)
        await db.commit()
    # Step 1: the Brighton Supervisor is refused London's route in plain words
    with pytest.raises(access_commands.Refused, match="belongs to LON, and your access covers BRI only"):
        await commands.run(_command("u-sup", "watch_add", {"kind": "route", "entity_id": "R21"}, "Sam"), mirror=mirror, now=NOW)
    # Step 2: the all-sites manager's watch is saved at London, never company-wide
    await commands.run(_site_command("u-ops", "watch_add", {"kind": "route", "entity_id": "R21"}, site_id="all"),
                       mirror=mirror, now=NOW)
    async with async_session() as db:
        watch = (await db.execute(select(Watch).where(Watch.customer_code == CC, Watch.kind == "route"))).scalar_one()
        assert watch.entity_ref["warehouses"] == ["LON"] and watch.site_id == "LON"
    # Step 3: a route whose deliveries name no warehouse cannot be placed, so nobody may watch it
    with pytest.raises(access_commands.Refused, match="can't tell which site route R30 belongs to yet"):
        await commands.run(_site_command("u-ops", "watch_add", {"kind": "route", "entity_id": "R30"}, site_id="all"),
                           mirror=mirror, now=NOW)


async def test_an_old_route_watch_with_no_warehouses_reads_nothing_company_wide_and_raises_no_alert():
    """Chunk 318: a route watch saved before warehouses were kept is never read across every
    warehouse; it shows that its site is unknown, stays quiet, and is not given a site."""
    mirror = InMemoryMirrorWriter()
    async with async_session() as db:
        db.add_all([_at_risk("D-1", "left_behind", route="R14"),
                    _at_risk("D-L1", "left_behind", route="R14", customer="Camden Deli", warehouse="LON")])
        old = _old_watch("u-ops", "route", "R14", "Route R14")
        old.alert, old.last_status = {"rule": "tier_from", "tier": "at_risk"}, "on_track"
        db.add(old)
        await db.commit()
    assert await _tick(NOW + timedelta(seconds=5), mirror) == {CC: 0}
    async with async_session() as db:
        watch = (await db.execute(select(Watch).where(Watch.customer_code == CC, Watch.kind == "route"))).scalar_one()
        assert watch.status == "active" and watch.site_id is None and not watch.entity_ref.get("warehouses")
        assert watch.last_status == "idle" and watch.last_value["open"] == 0
        assert watch.last_summary == "can't tell which site route R14 belongs to, so no data is shown"
        alerts = (await db.execute(select(WatchEvent).where(WatchEvent.watch_id == watch.id,
                                                            WatchEvent.is_alert.is_(True)))).scalars().all()
        assert alerts == []


def test_the_migration_keeps_the_site_in_the_unique_key_and_on_the_events_and_goes_back():
    import asyncio
    import os
    import subprocess
    import sys

    from sqlalchemy import text as sql
    from sqlalchemy.ext.asyncio import create_async_engine
    from app.settings import settings

    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    alembic = [sys.executable, "-m", "alembic"]

    async def read() -> tuple[str, set[str]]:
        engine = create_async_engine(settings.database_url)
        try:
            async with engine.connect() as conn:
                index = (await conn.execute(sql("SELECT indexdef FROM pg_indexes WHERE indexname = 'uq_watches_active'"))).scalar_one()
                columns = {r[0] for r in await conn.execute(sql(
                    "SELECT column_name FROM information_schema.columns WHERE table_name = 'watch_events'"))}
            return index, columns
        finally:
            await engine.dispose()

    def state() -> tuple[str, set[str]]:
        return asyncio.run(read())

    index, columns = state()
    assert "site_id" in index and "NULLS NOT DISTINCT" in index and {"site_id", "company"} <= columns
    subprocess.run([*alembic, "downgrade", "d9a3c5e7f1b4"], cwd=root, check=True, capture_output=True)
    try:
        index, columns = state()
        assert "site_id" not in index and "company" in index and not ({"site_id", "company"} & columns)
    finally:
        subprocess.run([*alembic, "upgrade", "head"], cwd=root, check=True, capture_output=True)
    index, columns = state()
    assert "site_id" in index and {"site_id", "company"} <= columns


# ==================================================== 9. chunk 320: a watch before its first check

async def test_a_new_watch_is_published_before_its_first_check_and_fills_in_when_the_worker_runs():
    """Chunk 320: the row the edge reads for a brand new watch carries no value, no status and no
    checked_at, because commands._add mirrors the person's row the moment the watch is stored and
    the worker has not looked at it yet. The same watch fills in on the first tick. The edge draws
    "Waiting for first check" from checked_at being null (edge step 121), so this is the guard that
    the field stays empty until something really has checked it.
    """
    mirror = InMemoryMirrorWriter()
    async with async_session() as db:
        db.add(_lookup("item description", "104568", "ItemDescription", "Ginger"))
        db.add_all([_pick("104568", "A-12-03", when=NOW - timedelta(minutes=n + 1)) for n in range(7)])
        await db.commit()
    # Step 1: the eye adds it and the row goes out at once; nothing has checked it
    await commands.run(_command("u-sup", "watch_add", {"kind": "product", "entity_id": "104568", "via": "eye"}, "Sam"),
                       mirror=mirror, now=NOW)
    row = json.loads(mirror.items[(f"EYE#{CC}", "USER#u-sup#WATCHES")].payload_json)
    fresh = row["watches"][0]
    assert fresh["checked_at"] is None and fresh["value"] == {} and fresh["status"] is None
    assert fresh["status_text"] == "Not checked yet" and fresh["summary"] == "not checked yet"
    assert fresh["changed_at"] is None
    async with async_session() as db:
        w = (await db.execute(select(Watch).where(Watch.customer_code == CC))).scalar_one()
        assert w.last_checked_at is None and w.last_value is None and w.next_check_at == NOW
    # Step 2: the first tick reads the seven picks and fills the same watch in
    assert await _tick(NOW + timedelta(seconds=5), mirror) == {CC: 0}
    row = json.loads(mirror.items[(f"EYE#{CC}", "USER#u-sup#WATCHES")].payload_json)
    checked = row["watches"][0]
    assert checked["id"] == fresh["id"]
    assert checked["checked_at"] == (NOW + timedelta(seconds=5)).isoformat()
    assert checked["value"]["picks"] == 7 and checked["status"] == "picking"
    assert checked["summary"] == "7 picks today" and checked["status_text"] == "Picking fine"
    # Step 3: a real zero is a real zero, not a missing check
    async with async_session() as db:
        await db.execute(delete(AnalyticsFact).where(AnalyticsFact.customer_code == CC))
        await db.commit()
    assert await _tick(NOW + timedelta(hours=25), mirror) == {CC: 0}
    row = json.loads(mirror.items[(f"EYE#{CC}", "USER#u-sup#WATCHES")].payload_json)
    quiet = row["watches"][0]
    assert quiet["value"]["picks"] == 0 and quiet["status"] == "no_activity"
    assert quiet["checked_at"] == (NOW + timedelta(hours=25)).isoformat()
