"""Chunk 358: a delivery that does not match can be marked as explained, with a reason.

Whoever may act on the board (`run_actions`) marks a delivery of a site they hold. The reason is
stored with the delivery (company, site and number together), the delivery leaves "Doesn't match"
and carries its reason, and taking it back puts it back. Refused on test data, and every change and
refusal is one audit line. The row also says how many packing photos the warehouse took.
"""
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import delete, select

from app.config.database import async_session
from app.persistence.models.access import AuditEvent
from app.persistence.models.analytics_fact import AnalyticsFact
from app.persistence.models.customer import Customer
from app.persistence.models.delivery_explanation import DeliveryExplanation
from app.persistence.models.tenant_site import TenantSite
from app.services.access.people import users
from app.services.teams import deliveries_page, delivery_explanations
from app.services.teams.command_outcome import Refused
from app.services.teams.commands import is_data_action
from app.services.teams.contracts import Command, QuestionJob
from app.services.teams.mirror import InMemoryMirrorWriter
from app.services.teams.sites import Site, company_reader
from tests.company_fixtures import COMPANY, enabled_company

CC = "test_c358"
NOW = datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc)
SUPER = users.Actor.system("superadmin")
BRIGHTON = Site("BRI", "Brighton")


def _fact(method, *, delivery, hours_ago, warehouse="BRI", company=COMPANY, item=None, quantity=None, **attributes):
    when = NOW - timedelta(hours=hours_ago)
    return AnalyticsFact(
        id=uuid.uuid4(), customer_code=CC, source_transaction_id=uuid.uuid4(), source_started_at=when,
        source_version_hash=uuid.uuid4().hex[:8], revision=1, event_time=when, business_date=when.date(),
        method=method, status="success", company=company, warehouse=warehouse, item_number=item,
        delivery_number=delivery, quantity=quantity, user_name="PICKER1", created_at=when,
        quantity_classification="pick" if method == "ConfirmPickLine" else None, attributes=attributes)


async def _wipe() -> None:
    async with async_session() as db:
        for model in (AnalyticsFact, AuditEvent, DeliveryExplanation):
            await db.execute(delete(model).where(model.customer_code == CC))
        await db.execute(delete(Customer).where(Customer.customer_code == CC))
        await db.commit()


@pytest.fixture(autouse=True)
async def people():
    await _wipe()
    async with async_session() as db:
        db.add(Customer(customer_code=CC, display_name="C358", timezone="Europe/London"))
        await db.flush()
        db.add(enabled_company(CC))
        db.add_all([TenantSite(customer_code=CC, site_id="BRI", name="Brighton", sort_order=1),
                    TenantSite(customer_code=CC, site_id="LON", name="London", sort_order=2)])
        # delivery 35130 of Brighton: one line picked 30 hours ago and never load-scanned, three packing photos
        db.add_all([
            _fact("NewDeliveryPackage", delivery="35130", hours_ago=31, CustomerName="Customer A", Route="R04", DepartureDate="20261215"),
            _fact("ConfirmPickLine", delivery="35130", hours_ago=30, item="102660", quantity="4", OrderNumber="900", OrderLine="10",
                  PackageNumber="P1"),
            *[_fact("RecordPackingPhoto", delivery="35130", hours_ago=30, Filename=f"p{n}.jpg") for n in range(3)],
            # London reuses the number for a delivery of its own
            _fact("ConfirmPickLine", delivery="35130", hours_ago=30, warehouse="LON", item="102660", quantity="2", OrderNumber="901",
                  OrderLine="10", PackageNumber="P1"),
        ])
        await db.commit()
        for object_id, name, role, sites in (("u-sup", "Sam", "supervisor", ("BRI",)), ("u-adm", "Ada", "admin", None),
                                             ("u-pick", "Pat", "picker", ("BRI",))):
            await users.create_user(db, CC, object_id, actor=SUPER, now=NOW, send_welcome=False, change=users.UserChange(
                display_name=name, role_code=role, site_ids=sites or (), all_sites=sites is None))
        await db.commit()
    yield
    await _wipe()


def _job(sender: str, kind: str, payload: dict) -> QuestionJob:
    return QuestionJob(job_id=f"j-{uuid.uuid4()}", tenant_id="t", customer_code=CC, conversation_id="c",
                       sender_object_id=sender, sender_name=sender, question=kind, source="tab", site_id="BRI",
                       command=Command(kind=kind, by=sender, payload=payload))


async def _row(site: Site = BRIGHTON) -> dict:
    async with async_session() as db, company_reader(db, CC, site=site) as reader:
        return await deliveries_page.compute(reader, CC, site, now=NOW)


async def test_a_supervisor_marks_their_sites_delivery_as_explained_and_it_leaves_the_mismatches():
    before = await _row()
    assert (before["windows"]["week"]["mismatched"], before["deliveries"][0]["state"]) == (1, "mismatch")
    assert before["deliveries"][0]["packing_photos"] == 3
    mirror = InMemoryMirrorWriter()
    out = await delivery_explanations.run(_job("u-sup", "delivery_explain", {
        "site_id": "BRI", "delivery": "35130", "reason": "damaged_in_transit", "note": "tray crushed"}), mirror=mirror, now=NOW)
    assert out.text == "Delivery 35130 marked as explained: damaged in transit"
    after = await _row()
    week = after["windows"]["week"]
    assert (week["mismatched"], week["explained"], week["lines_missing"]) == (0, 1, 1)
    row = after["deliveries"][0]
    assert row["state"] == "explained" and row["lost"][0]["picked"] == "4"
    assert row["explained"] == {"reason": "damaged_in_transit", "reason_text": "Damaged in transit", "note": "tray crushed",
                                "by": "u-sup", "at": NOW.isoformat()}
    # the page's row was rewritten at once, so the tab shows it on its next read
    assert any(sk.endswith("SITE#BRI#DELIVERIES") for _pk, sk in mirror.items)
    # London's delivery of the same number is its own, and still does not match
    assert (await _row(Site("LON", "London")))["deliveries"][0]["state"] == "mismatch"
    async with async_session() as db:
        events = (await db.execute(select(AuditEvent).where(AuditEvent.customer_code == CC,
                                                            AuditEvent.action == "delivery.explain"))).scalars().all()
    assert [e.decision for e in events] == ["allowed"]


async def test_the_reason_can_be_changed_and_taken_back():
    for reason in ("picked_short", "driver_error"):
        await delivery_explanations.run(_job("u-sup", "delivery_explain", {"site_id": "BRI", "delivery": "35130", "reason": reason}),
                                        mirror=InMemoryMirrorWriter(), now=NOW)
    assert (await _row())["deliveries"][0]["explained"]["reason_text"] == "Driver error"
    out = await delivery_explanations.run(_job("u-sup", "delivery_explain_clear", {"site_id": "BRI", "delivery": "35130"}),
                                          mirror=InMemoryMirrorWriter(), now=NOW)
    assert out.text == "Delivery 35130 is no longer marked as explained"
    assert (await _row())["deliveries"][0]["state"] == "mismatch"


@pytest.mark.parametrize("sender, payload, words", [
    ("u-pick", {"site_id": "BRI", "delivery": "35130", "reason": "other"}, "may not mark deliveries"),
    ("u-sup", {"site_id": "LON", "delivery": "35130", "reason": "other"}, "London is not one of your sites"),
    ("u-sup", {"site_id": "BRI", "delivery": "35130", "reason": "because"}, "is not a reason"),
    ("u-sup", {"site_id": "BRI", "delivery": "39999", "reason": "other"}, "is not one of Brighton's recent deliveries"),
    ("u-sup", {"site_id": "ZZZ", "delivery": "35130", "reason": "other"}, "is not one of this customer's sites"),
])
async def test_what_is_refused_stores_nothing_and_is_audited(sender, payload, words):
    with pytest.raises(Refused, match=words):
        await delivery_explanations.run(_job(sender, "delivery_explain", payload), mirror=InMemoryMirrorWriter(), now=NOW)
    async with async_session() as db:
        assert (await db.execute(select(DeliveryExplanation).where(DeliveryExplanation.customer_code == CC))).all() == []
        refused = (await db.execute(select(AuditEvent).where(AuditEvent.customer_code == CC,
                                                             AuditEvent.action.like("delivery.%")))).scalars().all()
    assert [e.decision for e in refused] == ["refused"]


def test_marking_a_delivery_acts_on_data_so_it_is_refused_on_test_data():
    assert is_data_action("delivery_explain") and is_data_action("delivery_explain_clear")
    assert set(delivery_explanations.REASONS) == {"damaged_in_transit", "picked_short", "customer_refused", "driver_error", "other"}
