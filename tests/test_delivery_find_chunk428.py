"""Chunk 428: one delivery looked up by its number, from the finder of the Teams Deliveries page.

Whoever may see a site may look for a delivery there. The backend reads the delivery's settled
facts inside the enabled company, builds its row and writes it under the job that asked, where
the edge reads it for the overlay. A number nobody picked in the period is a row that says so. The
look-up changes nothing, and it is refused on test data like every delivery command.
"""
import json
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import delete

from app.config.database import async_session
from app.persistence.models.access import AuditEvent
from app.persistence.models.analytics_fact import AnalyticsFact
from app.persistence.models.customer import Customer
from app.persistence.models.tenant_site import TenantSite
from app.services.access.people import users
from app.services.teams import commands, delivery_lookup
from app.services.teams.command_outcome import Refused
from app.services.teams.contracts import Command, QuestionJob
from app.services.teams.mirror import InMemoryMirrorWriter
from tests.company_fixtures import COMPANY, enabled_company

CC = "test_c428"
NOW = datetime(2026, 12, 30, 12, 0, tzinfo=timezone.utc)
SUPER = users.Actor.system("superadmin")
LINK = "https://store.file.core.windows.net/share/PackingPhotos/35130_1-2_20261229_054200.jpg"


def _fact(method, *, delivery="35130", hours_ago, warehouse="BRI", item=None, quantity=None, status="success", **attributes):
    when = NOW - timedelta(hours=hours_ago)
    return AnalyticsFact(
        id=uuid.uuid4(), customer_code=CC, source_transaction_id=uuid.uuid4(), source_started_at=when,
        source_version_hash=uuid.uuid4().hex[:8], revision=1, event_time=when, business_date=when.date(),
        method=method, status=status, company=COMPANY, warehouse=warehouse, item_number=item,
        delivery_number=delivery, quantity=quantity, user_name="PK1", from_location=attributes.pop("place", None),
        created_at=when, quantity_classification="pick" if method == "ConfirmPickLine" else None, attributes=attributes)


async def _wipe() -> None:
    async with async_session() as db:
        for model in (AnalyticsFact, AuditEvent):
            await db.execute(delete(model).where(model.customer_code == CC))
        await db.execute(delete(Customer).where(Customer.customer_code == CC))
        await db.commit()


@pytest.fixture(autouse=True)
async def people():
    await _wipe()
    async with async_session() as db:
        db.add(Customer(customer_code=CC, display_name="C428", timezone="Europe/London"))
        await db.flush()
        db.add(enabled_company(CC))
        db.add_all([TenantSite(customer_code=CC, site_id="BRI", name="Brighton", sort_order=1),
                    TenantSite(customer_code=CC, site_id="LON", name="London", sort_order=2)])
        db.add_all([
            # delivery 35130 of Brighton: two lines in two packages, only the first load-scanned
            _fact("NewDeliveryPackage", hours_ago=31, CustomerName="Customer A", Route="R04", DepartureDate="20261230",
                  Packaging="CARBOX", EmployeeName="Pat Picker", **{"resp.value": "35130/1-1"}),
            _fact("ConfirmPickLine", hours_ago=30.9, item="102660", quantity="3", place="C12", OrderNumber="900",
                  OrderLine="10", PackageNumber="35130/1-1", EmployeeName="Pat Picker"),
            _fact("ConfirmPickLine", hours_ago=30.4, item="101934", quantity="2", place="C14", OrderNumber="900",
                  OrderLine="20", PackageNumber="35130/1-2", EmployeeName="Pat Picker"),
            _fact("RecordPackingPhoto", hours_ago=30.3, PackageNumber="35130/1-2", EmployeeName="Pat Picker",
                  Filename="35130_1-2_20261229_054200.jpg", **{"resp.value": LINK}),
            _fact("LoadDeliveryPackage", hours_ago=6, PackageNumber="35130/1-1", LoadingDock="BRI03", EmployeeName="Lee Loader"),
            # London reuses the number, and picked it later
            _fact("ConfirmPickLine", hours_ago=2, warehouse="LON", item="500", quantity="1", OrderNumber="901", OrderLine="10",
                  PackageNumber="35130/9-1"),
            # 34720 was picked fifteen days ago
            _fact("ConfirmPickLine", delivery="34720", hours_ago=15 * 24, item="300520", quantity="3", OrderNumber="880",
                  OrderLine="10", PackageNumber="34720/1-1"),
            # another delivery's facts are never part of this one
            _fact("ConfirmPickLine", delivery="35131", hours_ago=3, item="1", quantity="9", OrderNumber="902", OrderLine="10",
                  PackageNumber="35131/1-1"),
        ])
        await db.commit()
        for object_id, name, role, sites in (("u-sup", "Sam", "supervisor", ("BRI",)), ("u-adm", "Ada", "admin", None)):
            await users.create_user(db, CC, object_id, actor=SUPER, now=NOW, send_welcome=False, change=users.UserChange(
                display_name=name, role_code=role, site_ids=sites or (), all_sites=sites is None))
        await db.commit()
    yield
    await _wipe()


def _job(sender: str, payload: dict) -> QuestionJob:
    return QuestionJob(job_id=f"j-{uuid.uuid4()}", tenant_id="t", customer_code=CC, conversation_id="c",
                       sender_object_id=sender, sender_name=sender, question="delivery_find", source="tab", site_id="BRI",
                       command=Command(kind="delivery_find", by=sender, payload=payload))


async def _find(sender: str, payload: dict) -> tuple[str, dict]:
    """The line the look-up answers with, and the row it wrote under its job."""
    mirror, job = InMemoryMirrorWriter(), _job(sender, payload)
    out = await delivery_lookup.run(job, mirror=mirror, now=NOW)
    ((key, envelope),) = mirror.items.items()
    assert key == (f"EYE#{CC}", f"JOB#{job.job_id}#DELIVERY") and envelope.ttl == int(NOW.timestamp()) + 3600
    return out.text, json.loads(envelope.payload_json)


async def test_a_supervisor_finds_a_delivery_of_their_site_with_its_lines_packages_and_photos():
    text, row = await _find("u-sup", {"site_id": "BRI", "delivery": "35130", "days": 10})
    assert text == "Delivery 35130 found"
    assert (row["found"], row["site_id"], row["delivery"], row["days"], row["timezone"]) == (True, "BRI", "35130", 10, "Europe/London")
    assert (row["customer"], row["route"], row["day"], row["state"]) == ("Customer A", "R04", "2026-12-30", "mismatch")
    assert [(ln["item"], ln["picked"], ln["loaded"], ln["state"], ln["places"]) for ln in row["lines"]] == [
        ("102660", "3", "3", "loaded", ["C12"]), ("101934", "2", "0", "missing", ["C14"])]
    assert [(p["package"], p["state"], p["dock"], p["photos"]) for p in row["packages"]] == [
        ("35130/1-1", "loaded", "BRI03", 0), ("35130/1-2", "missing", None, 1)]
    assert [(p["file"], p["store"], p["link"]) for p in row["photos"]] == [("35130_1-2_20261229_054200.jpg", "file_share", LINK)]
    assert row["steps"]["loaded"]["of"] == 2 and row["counts"]["lines_missing"] == 1
    # London's delivery of the same number is another delivery; the door has no source yet
    assert row["other_sites"] == [] and row["capabilities"]["epod"] is False and row["incomplete"] is False


async def test_a_site_outside_the_persons_scope_is_refused_and_nothing_is_written():
    mirror = InMemoryMirrorWriter()
    with pytest.raises(Refused, match="not one of your sites"):
        await delivery_lookup.run(_job("u-sup", {"site_id": "LON", "delivery": "35130"}), mirror=mirror, now=NOW)
    with pytest.raises(Refused, match="every site"):
        await delivery_lookup.run(_job("u-sup", {"site_id": "all", "delivery": "35130"}), mirror=mirror, now=NOW)
    with pytest.raises(Refused, match="no active access record"):
        await delivery_lookup.run(_job("u-nobody", {"site_id": "BRI", "delivery": "35130"}), mirror=mirror, now=NOW)
    with pytest.raises(Refused, match="not one of this customer's sites"):
        await delivery_lookup.run(_job("u-adm", {"site_id": "XYZ", "delivery": "35130"}), mirror=mirror, now=NOW)
    assert mirror.items == {}


async def test_only_a_number_is_looked_for():
    for bad in ("", "35130; drop", "abc", "1" * 13, "35130_"):
        with pytest.raises(Refused, match="digits"):
            await delivery_lookup.run(_job("u-sup", {"site_id": "BRI", "delivery": bad}), mirror=InMemoryMirrorWriter(), now=NOW)


async def test_for_every_site_the_one_that_picked_last_is_shown_and_the_others_are_named():
    text, row = await _find("u-adm", {"site_id": "all", "delivery": "35130"})
    assert (text, row["site_id"], row["other_sites"]) == ("Delivery 35130 found", "LON", ["BRI"])
    assert [ln["item"] for ln in row["lines"]] == ["500"]


async def test_a_number_nobody_picked_in_the_period_is_a_row_that_says_so():
    text, row = await _find("u-sup", {"site_id": "BRI", "delivery": "99999"})
    assert text == "No delivery 99999 in the past 10 days"
    assert (row["found"], row["delivery"], row["days"], row["site_id"]) == (False, "99999", 10, "BRI")
    assert "lines" not in row


async def test_the_period_is_ten_days_unless_thirty_or_ninety_is_asked_for():
    assert (await _find("u-sup", {"site_id": "BRI", "delivery": "34720"}))[1]["found"] is False
    assert (await _find("u-sup", {"site_id": "BRI", "delivery": "34720", "days": 7}))[1]["days"] == 10
    text, row = await _find("u-sup", {"site_id": "BRI", "delivery": "34720", "days": 30})
    assert (text, row["found"], row["days"], row["lines"][0]["picked"]) == ("Delivery 34720 found", True, 30, "3")


async def test_without_a_page_store_the_look_up_says_it_cannot_be_shown(monkeypatch):
    monkeypatch.setattr(delivery_lookup, "build_mirror_writer_from_settings", lambda: None)
    with pytest.raises(Refused, match="cannot be shown"):
        await delivery_lookup.run(_job("u-sup", {"site_id": "BRI", "delivery": "35130"}), now=NOW)


async def test_it_is_a_delivery_command_routed_by_the_command_runner_and_refused_on_test_data(monkeypatch):
    assert commands.is_data_action("delivery_find")
    seen = []

    async def fake(job):
        seen.append(job.command.kind)
        return "found"

    async def live(job):
        return None

    monkeypatch.setattr(delivery_lookup, "run", fake)
    monkeypatch.setattr(commands, "refuse_in_test", live)
    assert await commands.run_command(_job("u-sup", {"site_id": "BRI", "delivery": "35130"})) == "found"
    assert seen == ["delivery_find"]
