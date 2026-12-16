"""Chunk 357: the Deliveries page's rows, read inside the enabled company and site and mirrored.

`site_deliveries` holds the last 7 days by departure day: the totals of three windows, every
delivery and the lost lines of those that do not match. `site_delivery_customers` holds 30 days per
customer. Only Picked and Loaded are known, so the capabilities are all off and no door or credit
figure is in either row.
"""
import json
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import delete

from app.config.database import async_session
from app.persistence.models.analytics_fact import AnalyticsFact
from app.services.teams import deliveries_page
from app.services.teams.mirror import InMemoryMirrorWriter
from app.services.teams.sites import Site
from tests.test_sweeps_company_chunk286 import CC, _enable, clean  # noqa: F401

PK = f"EYE#{CC}"


@pytest.fixture(autouse=True)
async def no_facts_left_behind():
    """The shared wipe leaves analytics facts in place, so each test here removes its own."""
    yield
    async with async_session() as db:
        await db.execute(delete(AnalyticsFact).where(AnalyticsFact.customer_code == CC))
        await db.commit()
NOW = datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc)
ALPHA = Site("AAA", "Alpha")


def _fact(method: str, *, delivery: str, hours_ago: float, company: str | None = "701", warehouse: str = "AAA",
          item: str | None = None, quantity: str | None = None, **attributes) -> AnalyticsFact:
    when = NOW - timedelta(hours=hours_ago)
    return AnalyticsFact(
        id=uuid.uuid4(), customer_code=CC, source_transaction_id=uuid.uuid4(), source_started_at=when,
        source_version_hash=uuid.uuid4().hex[:8], revision=1, event_time=when, business_date=when.date(),
        method=method, status="success", company=company, warehouse=warehouse, item_number=item,
        delivery_number=delivery, quantity=quantity, user_name="PICKER1", created_at=when,
        quantity_classification="pick" if method == "ConfirmPickLine" else None, attributes=attributes)


def _pick(delivery, line, item, qty, package, **kw):
    return _fact("ConfirmPickLine", delivery=delivery, hours_ago=kw.pop("hours_ago", 30), item=item, quantity=qty,
                 OrderNumber="900" + delivery[-2:], OrderLine=line, PackageNumber=package, QuantityPicked=qty, **kw)


def _label(delivery, customer, route, day, **kw):
    return _fact("NewDeliveryPackage", delivery=delivery, hours_ago=kw.pop("hours_ago", 31), CustomerName=customer,
                 CustomerPostCode="AA1 1AA", Route=route, DepartureDate=day, **kw)


def _load(delivery, package, **kw):
    return _fact("LoadDeliveryPackage", delivery=delivery, hours_ago=kw.pop("hours_ago", 28), PackageNumber=package, **kw)


async def _plant(*facts):
    async with async_session() as db:
        db.add_all(facts)
        await db.commit()


async def _week():
    """Company 701 at AAA: delivery 35130 short one line at loading, 35102 fully loaded, 35140 still
    waiting; company 702 at the same warehouse code has a delivery of its own."""
    await _plant(
        _label("35130", "Customer A", "R04", "20261215"), _pick("35130", "10", "102660", "4", "P1"),
        _pick("35130", "20", "101934", "2", "P2"), _load("35130", "P2"),
        _label("35102", "Customer B", "R06", "20261215"), _pick("35102", "10", "102660", "3", "P3"), _load("35102", "P3"),
        _label("35140", "Customer A", "R04", "20261216", hours_ago=2), _pick("35140", "10", "102660", "1", "P4", hours_ago=1),
        _label("35999", "Customer Z", "R09", "20261215", company="702"),
        _pick("35999", "10", "102660", "9", "P1", company="702"),
    )


async def test_the_row_carries_the_totals_every_delivery_and_the_lost_lines_of_the_mismatch():
    await _week()
    await _enable("701")
    async with async_session() as db, deliveries_page.company_reader(db, CC, site=ALPHA) as reader:
        row = await deliveries_page.compute(reader, CC, ALPHA, now=NOW)
    assert row["available"] is True and row["site_id"] == "AAA" and row["scope"] == "Alpha"
    assert row["capabilities"] == {"epod": False, "epod_notes": False, "epod_photos": False, "credit_notes": False}
    week = row["windows"]["week"]
    assert (week["deliveries"], week["mismatched"], week["waiting"]) == (3, 1, 1)
    assert (week["lines_picked"], week["lines_loaded"], week["lines_missing"]) == (4, 2, 1)
    assert week["top_customer"] == {"name": "Customer A", "times": 1}
    # yesterday is the departure day of the two judged deliveries; today's is still waiting
    assert (row["windows"]["yesterday"]["deliveries"], row["windows"]["today"]["deliveries"]) == (2, 1)
    by_number = {d["delivery"]: d for d in row["deliveries"]}
    assert set(by_number) == {"35130", "35102", "35140"}       # never company 702's delivery
    short = by_number["35130"]
    assert (short["state"], short["customer"], short["route"], short["day"]) == ("mismatch", "Customer A", "R04", "2026-12-15")
    assert short["missing_words"] == "102660 not loaded" and short["lost"][0]["picked"] == "4"
    assert by_number["35102"]["state"] == "matched" and by_number["35140"]["state"] == "waiting"
    # nothing about the door or about money is in the row
    text = json.dumps(row)
    assert "credit" not in text.replace("credit_notes", "") and "delivered" not in text and "accepted" not in text
    # a delivery that matched is a short row: nobody opens it, and a week has hundreds of them
    assert set(by_number["35102"]) == {"site_id", "delivery", "customer", "route", "day", "state", "lines", "lines_loaded"}


async def test_a_label_the_wms_answered_with_a_warning_still_names_the_customer():
    # found on live data: 87 deliveries in 10 days had only labels with status "soft"
    soft = _label("35130", "Customer A", "R04", "20261215")
    soft.status = "soft"
    await _plant(soft, _pick("35130", "10", "102660", "4", "P1"), _load("35130", "P1"))
    await _enable("701")
    async with async_session() as db, deliveries_page.company_reader(db, CC, site=ALPHA) as reader:
        row = await deliveries_page.compute(reader, CC, ALPHA, now=NOW)
    assert (row["deliveries"][0]["customer"], row["deliveries"][0]["route"]) == ("Customer A", "R04")


async def test_a_load_scan_of_another_company_or_site_never_loads_this_companys_line():
    await _plant(_label("35130", "Customer A", "R04", "20261215"), _pick("35130", "10", "102660", "4", "P1"),
                 _load("35130", "P1", company="702"), _load("35130", "P1", warehouse="BBB"))
    await _enable("701")
    async with async_session() as db, deliveries_page.company_reader(db, CC, site=ALPHA) as reader:
        row = await deliveries_page.compute(reader, CC, ALPHA, now=NOW)
    assert row["deliveries"][0]["state"] == "mismatch"


async def test_the_customer_row_holds_thirty_days_per_customer():
    await _week()
    await _plant(_label("35001", "Customer A", "R04", "20261201", hours_ago=380),
                 _pick("35001", "10", "102660", "2", "P7", hours_ago=379))
    await _enable("701")
    async with async_session() as db, deliveries_page.company_reader(db, CC, site=ALPHA) as reader:
        row = await deliveries_page.compute_customers(reader, CC, ALPHA, now=NOW)
    assert row["available"] is True and row["days"] == 30
    a = next(c for c in row["customers"] if c["customer"] == "Customer A")
    assert (a["deliveries"], a["mismatched"]) == (3, 2)
    assert a["repeats"] == [{"item": "102660", "name": "102660", "times": 2, "how": "not loaded"}]
    # each delivery day as [day, deliveries, lines missing], oldest first, for the month strip
    assert a["days"] == [["2026-12-01", 1, 1], ["2026-12-15", 1, 1], ["2026-12-16", 1, 0]]
    assert [m["delivery"] for m in a["mismatches"]] == ["35130", "35001"] and "postcode" not in a["mismatches"][0]
    assert {c["customer"] for c in row["customers"]} == {"Customer A", "Customer B"}


async def test_a_sweep_writes_both_rows_for_all_and_each_site_and_a_failing_customer_row_keeps_the_page(monkeypatch):
    await _week()
    await _enable("701")
    mirror = InMemoryMirrorWriter()
    assert await deliveries_page.sweep_once(mirror, only=[CC]) == [CC]
    assert sorted(sk for _pk, sk in mirror.items if sk.startswith("CO#")) == [
        "CO#701#SITE#AAA#DELIVERIES", "CO#701#SITE#AAA#DELIVERYCUSTOMERS",
        "CO#701#SITE#all#DELIVERIES", "CO#701#SITE#all#DELIVERYCUSTOMERS"]

    async def broken(*_args, **_kwargs):
        raise RuntimeError("the customer read failed")

    monkeypatch.setattr(deliveries_page, "compute_customers", broken)
    again = InMemoryMirrorWriter()
    assert await deliveries_page.sweep_once(again, only=[CC]) == [CC]
    assert sorted(sk for _pk, sk in again.items if sk.startswith("CO#")) == [
        "CO#701#SITE#AAA#DELIVERIES", "CO#701#SITE#all#DELIVERIES"]


def test_an_oversized_row_drops_matched_deliveries_first_and_says_so_with_the_totals_whole():
    matched = [{"delivery": str(n), "state": "matched", "lost": [], "pad": "x" * 300} for n in range(200)]
    short = [{"delivery": "s1", "state": "mismatch", "lost": [{"line": "10"}], "pad": "x" * 300}]
    row = {"windows": {"week": {"deliveries": 201}}, "deliveries": short + matched}
    fitted = deliveries_page.fit(row, max_bytes=20_000)
    assert deliveries_page._size(fitted) <= 20_000
    assert fitted["deliveries"][0]["delivery"] == "s1" and fitted["windows"]["week"]["deliveries"] == 201
    assert fitted["trimmed"] and 0 < len(fitted["deliveries"]) < 201
