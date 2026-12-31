"""Chunk 426: the Floor page's rows, read from the stored scans and WMS answers and mirrored.

Five rows for each site named in TEAMS_FLOOR_SITES: what was known before the night, and the scans
and orders of tonight and last night. Everything is read inside the enabled company and the site.
"""
import uuid
from datetime import date, datetime, timedelta, timezone

import pytest
from sqlalchemy import delete

from app.config.database import async_session
from app.persistence.models.analytics_at_risk import AnalyticsAtRiskDelivery
from app.persistence.models.analytics_fact import AnalyticsFact
from app.persistence.models.job import Job
from app.persistence.models.log_entry import LogEntry, LogEntryType
from app.persistence.models.log_entry_assignment import LogEntryAssignment
from app.persistence.models.log_transaction import LogTransaction, LogTransactionStatus
from app.services import scoped_data
from app.services.scoped_data import DataScope, Place
from app.services.teams import floor_page
from app.services.teams.mirror import ChangeTracker, InMemoryMirrorWriter
from app.services.teams.sites import Site, company_reader
from app.settings import settings
from tests.test_sweeps_company_chunk286 import CC, _enable, clean  # noqa: F401

#: 03:00 at the site in winter; its night started at noon the day before.
NOW = datetime(2026, 12, 18, 3, 0, tzinfo=timezone.utc)
START = int(datetime(2026, 12, 17, 12, tzinfo=timezone.utc).timestamp())
ALPHA = Site("AAA", "Alpha")
FLOORS = {CC: {"AAA"}}


@pytest.fixture(autouse=True)
async def nothing_left_behind(monkeypatch):
    monkeypatch.setattr(floor_page, "_MEMORIES", {})
    # chunk 430 keeps more nights; these tests are about tonight and last night
    monkeypatch.setattr(settings, "teams_floor_earlier_nights", 1)
    await _enable("701")
    yield
    async with async_session() as db:
        for model in (LogEntryAssignment, LogEntry, LogTransaction, AnalyticsFact, AnalyticsAtRiskDelivery, Job):
            await db.execute(delete(model).where(model.customer_code == CC))
        await db.commit()


def _scan(method, hours_ago, *, status="success", kind="pick", company="701", warehouse="AAA", item="10",
          user="AREED", place=None, to=None, quantity=None, delivery=None, **attributes) -> AnalyticsFact:
    at = NOW - timedelta(hours=hours_ago)
    return AnalyticsFact(
        id=uuid.uuid4(), customer_code=CC, source_transaction_id=uuid.uuid4(), source_started_at=at,
        source_version_hash=uuid.uuid4().hex[:8], revision=1, event_time=at, business_date=at.date(),
        transaction_name="Pick", method=method, status=status, quantity_classification=kind, company=company,
        warehouse=warehouse, item_number=item, user_name=user, from_location=place, to_location=to, quantity=quantity,
        delivery_number=delivery, attributes=attributes, created_at=at)


def _pick(hours_ago, place="A01A", quantity=2, **more):
    return _scan("ConfirmPickLine", hours_ago, place=place, quantity=quantity, delivery="90001", to="LANE1-P",
                 PackageNumber="90001/1-1", **more)


async def _store(*rows) -> None:
    async with async_session() as db:
        db.add_all(rows)
        await db.commit()


async def _answer(method, answered, hours_ago, records, *, company="701", warehouse="AAA", item=None,
                  line_number=1) -> None:
    """One handheld call with what the WMS answered."""
    at = NOW - timedelta(hours=hours_ago)
    async with async_session() as db:
        job = Job(customer_code=CC, filename="t.log", document_type="transaction_log",
                  storage_key=f"{CC}/{uuid.uuid4().hex}/t.log", status="completed")
        db.add(job)
        await db.flush()
        call = LogTransaction(customer_code=CC, job_id=job.id, sealed=True, started_at=at, ended_at=at, date=at.date(),
                              duration_ms=100, method=method, transaction_name="Pick", company=company,
                              warehouse=warehouse, item_number=item, status=LogTransactionStatus.success,
                              row_fingerprint=uuid.uuid4().hex, attributes={})
        line = LogEntry(customer_code=CC, job_id=job.id, timestamp=at + timedelta(seconds=1), line_number=line_number,
                        raw_body="mi", entry_hash=uuid.uuid4().hex, source_file="x.log", level="INFO",
                        entry_type=LogEntryType("mi_result"), mi_transaction=answered, record_count=len(records),
                        fields={"records": records})
        db.add_all([call, line])
        await db.flush()
        db.add(LogEntryAssignment(customer_code=CC, entry_id=line.id, entry_ts=line.timestamp, transaction_id=call.id, seq=0))
        await db.commit()


def _balance(stock, place="A01A", item="10"):
    return {"ITNO": item, "WHSL": place, "STQT": f"{stock}.000000"}


async def _rows(now=NOW) -> dict:
    async with async_session() as db, company_reader(db, CC, site=ALPHA, session_factory=async_session) as reader:
        return await floor_page.compute(reader, CC, ALPHA, now=now)


def _events(row) -> list[dict]:
    """The packed scans opened again, as the page does it."""
    return [{field: row["words"][value] if field in row["shared"] else value
             for field, value in zip(row["fields"], event) if value is not None} for event in row["events"]]


async def test_a_night_holds_every_kind_of_scan_with_the_names_of_its_people():
    await _store(
        _scan("ReceiptPO", 9, place=None, Location="IN", Quantity="2", PurchaseOrderUoM="CS", EmployeeName="Ann Reed"),
        _scan("StockMove", 8, to="A01A", Location="IN", Quantity="12"), _pick(7),
        _scan("ConfirmPickLine", 6, kind="attempt", place="B02A", delivery="90001", ExpectedQuantity="4"),
        _scan("ReportCount", 5, Location="A01A", CountedQuantity="9", BalanceQuantity="10"),
        _scan("StockMoveToWaste", 4, to="WASTE", Location="A01A", Quantity="1"),
        _scan("LoadDeliveryPackage", 3, item=None, PackageNumber="90001/1-1"),
        _scan("StockMove", 2, status="error", Location="A01A", **{"resp.ErrorMessage": "Place is blocked"}),
    )
    row = (await _rows())["site_floor_tonight"]
    events = _events(row)

    assert [e["kind"] for e in events] == ["receipt", "move", "pick", "empty", "count", "waste", "load", "fail"]
    assert {e["who"] for e in events} == {"Ann Reed"} and row["people"] == {"Ann Reed": "Ann"}
    assert events[2] == {"at": 8 * 3600, "kind": "pick", "place": "A01A", "item": "10", "qty": 2, "who": "Ann Reed",
                         "delivery": "90001", "box": "90001/1-1", "lane": "LANE1-P"}
    assert (events[4]["qty"], events[4]["system"]) == (9, 10) and events[6]["delivery"] == "90001"
    assert (events[7]["what"], events[7]["reason"]) == ("StockMove", "Place is blocked")
    assert row["start"] == START and row["incomplete"] is False


async def test_only_the_enabled_companys_scans_and_answers_at_the_site_are_read():
    await _store(_pick(2), _pick(2, company="702"), _pick(2, warehouse="BBB"), _pick(2, company=None))
    await _answer("GetSummarisedBalanceDetails", "LstSumQty", 3, [_balance(20)])
    await _answer("GetSummarisedBalanceDetails", "LstSumQty", 3, [_balance(99, "Z99Z")], company="702")
    await _answer("GetSummarisedBalanceDetails", "LstSumQty", 3, [_balance(99, "Y99Y")], warehouse="BBB")
    built = await _rows()

    assert len(built["site_floor_tonight"]["events"]) == 1
    assert [line[:2] for line in built["site_floor_orders"]["stock"]] == [["A01A", "10"]]


async def test_the_orders_hold_what_a_delivery_wants_its_pick_lists_and_the_stock_over_time():
    line = {"RIDI": "90001", "PLSX": "1", "RIDN": "o1", "RIDL": "1", "RIDX": "0", "ITNO": "10", "TRQT": "5.000",
            "STAT": "40", "WHSL": "A01A", "UNMS": "EA"}
    await _answer("GetSummarisedBalanceDetails", "LstSumQty", 30, [_balance(20)])
    await _answer("ListPickLinesByUser", "SelPickDetail", 6, [line, {**line, "RIDL": "2", "ITNO": "11", "WHSL": "B01A"}])
    await _answer("ListPickLinesByUser", "SelPickDetail", 5, [line])
    await _store(_pick(4))
    orders = (await _rows())["site_floor_orders"]

    assert orders["stock"] == [["A01A", "10", [0, 20, 11 * 3600, 18]]]
    assert orders["lines"][0] == ["90001", "10", "A01A", [9 * 3600 + 1, 5], "EA", 9 * 3600 + 1, [11 * 3600, 2]]
    assert orders["lists"] == [["90001", "1", 9 * 3600 + 1, ["A01A", "10", "B01A", "11"]]]


async def test_the_facts_are_what_was_known_before_each_night():
    await _store(_pick(2), _pick(24), _pick(24 * 10), _pick(24 * 40),
                 _scan("ReportCount", 24 * 3, Location="A01A", CountedQuantity="9", BalanceQuantity="9"))
    facts = (await _rows())["site_floor"]

    assert facts["site_id"] == "AAA" and facts["scope"] == "Alpha" and facts["timezone"] == "Europe/London"
    code, picks, last_pick, last_count, waste, items = facts["nights"]["tonight"]["places"][0]
    assert (code, picks, last_pick, last_count, waste, items) == (
        "A01A", 2, -9 * 3600, (15 - 72) * 3600, [], [["10", 2]]), "tonight's pick is not in it, nor one 40 days old"
    assert facts["nights"]["last"]["places"][0][1] == 1
    assert facts["items"] == {"10": "Item 10"} and facts["capabilities"]["palletContents"] is False


async def test_a_delivery_brings_its_customer_and_how_its_risk_moved():
    at = NOW - timedelta(hours=1)
    await _store(_pick(2), AnalyticsAtRiskDelivery(
        customer_code=CC, delivery_number="90001", departure_date=date(2026, 12, 18), departure_at=NOW + timedelta(hours=2),
        route="LANE1", customer_name="Corner Cafe", company="701", warehouse="AAA", lines_expected=7, tier="at_risk", rule_version="v3", last_evaluated_at=NOW,
        tier_history=[{"at": at.isoformat(), "tier": "at_risk", "usual_ready_at": NOW.isoformat()}]))
    row = (await _rows())["site_floor_tonight"]

    assert row["deliveries"] == {"90001": {"route": "LANE1", "customer": "Corner Cafe", "expected": 7,
                                           "departure": 17 * 3600, "risk": [[14 * 3600, "at_risk", 15 * 3600]]}}


async def test_a_delivery_at_risk_is_there_before_anybody_scans_it():
    def due(number, tiers, hours=2):
        return AnalyticsAtRiskDelivery(
            customer_code=CC, delivery_number=number, departure_date=date(2026, 12, 18), departure_at=NOW + timedelta(hours=hours),
            route="LANE1", customer_name="Corner Cafe", company="701", warehouse="AAA", lines_expected=7, tier="none",
            rule_version="v3", last_evaluated_at=NOW, tier_history=tiers)
    risk, risk_before = ([{"at": (NOW - timedelta(hours=ago)).isoformat(), "tier": "at_risk"}] for ago in (0, 16))
    # The night runs from 15 hours ago to 9 hours from now; a lorry at noon is the work of the night before it
    await _store(due("90001", risk), due("90002", []), due("90003", risk_before, hours=-15), due("90004", risk, hours=9))
    row = await _rows()
    assert list(row["site_floor_tonight"]["deliveries"]) == ["90001", "90004"]
    assert list(row["site_floor_last_night"]["deliveries"]) == ["90003"]


async def test_a_site_that_moves_to_another_warehouse_forgets_the_old_one(monkeypatch):
    await _store(_pick(2), _pick(3, place="Z01A", warehouse="BBB"))
    assert [e["place"] for e in _events((await _rows())["site_floor_tonight"])] == ["A01A"]

    async def moved(db, code, *, company=None, **_more):
        return DataScope(code, site_ids=("AAA",), places=(Place("701", "BBB"),), company="701")

    monkeypatch.setattr(scoped_data, "sites_scope", moved)
    assert [e["place"] for e in _events((await _rows())["site_floor_tonight"])] == ["Z01A"]


async def test_a_sweep_writes_its_rows_per_drawn_site_once_until_something_changes(monkeypatch):
    await _store(_pick(2))
    mirror, tracker = InMemoryMirrorWriter(), ChangeTracker(max_age_seconds=1800)

    async def at_night(db, code, site, **more):
        return await real(db, code, site, now=NOW, **more)

    real = floor_page.compute
    monkeypatch.setattr(floor_page, "compute", at_night)
    sweep = lambda: floor_page.sweep_once(mirror, floors=FLOORS, only=[CC], tracker=tracker)  # noqa: E731

    assert await sweep() == [f"{CC}:AAA"]
    # five rows of tonight and last night, since chunk 430 the list of the kept nights, and since
    # chunk 431 the pulse, which says that the floor was looked at
    assert sorted(sk for _pk, sk in mirror.items) == [f"CO#701#SITE#AAA#{name}" for name in (
        "FLOOR", "FLOORDELIVERIES", "FLOORLASTNIGHT", "FLOORLASTORDERS", "FLOORORDERS", "FLOORPULSE", "FLOORTONIGHT")]
    await sweep()
    assert mirror.put_count == 7, "nothing changed, so nothing is written; the pulse waits its half minute"
    await _store(_pick(0.1))
    await sweep()
    assert mirror.put_count == 8, "a new pick changes tonight's scans only: no balance, no order"


async def test_a_site_with_no_drawn_floor_is_not_read_and_a_failure_is_reported_not_raised(monkeypatch):
    async def broken(*_args, **_kwargs):
        raise RuntimeError("the read failed")

    monkeypatch.setattr(floor_page, "compute", broken)
    assert await floor_page.sweep_once(InMemoryMirrorWriter(), floors={CC: {"BBB"}}, only=[CC]) == []
    assert await floor_page.sweep_once(InMemoryMirrorWriter(), floors=FLOORS, only=[CC]) == []
