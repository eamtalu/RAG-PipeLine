"""Chunk 306b: every card says what it is about and who is behind it, the same on Teams and the web.

The owner, 6 Dec 2026 (Phase 4 Triggers): a scoped card shows the real scope of its result
("Company 915 · Brighton"; a warehouse with no site "Company 911 · Warehouse BRI"; a system-wide alert
none), never the dashboard or the destination. Automated results say "Rule owner: <name>", manual runs
"Run by: <name>", ownerless system alerts "Source: eSmart Eye"; display names only. The lines are
written when the card is queued, so a card already sent never changes.

Pinned here
-----------
    place      company and warehouse to a site: an exact pair, a pair for any company, a site that is
               its own warehouse; unmapped shows the warehouse; nothing shows nothing
    places     a digest or rollup names each distinct scope, five at most
    lines      Scope first, then the attribution, then the card's own facts
    builders   transaction, advisory and routine cards carry the hints, never the viewer's site
    queue      a queued web error card has the lines in its stored payload; a re-publish changes nothing
"""

import uuid
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import delete, select

from app.config.database import async_session
from app.persistence.models.access import AuditEvent
from app.persistence.models.customer import Customer
from app.persistence.models.log_transaction import LogTransactionStatus
from app.persistence.models.notification import CustomerNotificationChannel, NotificationEvent as EventRow
from app.persistence.models.notification_group import NotificationGroup
from app.persistence.models.tenant_site import TenantSite, TenantSitePlace
from app.services.access.people import users
from app.services.advisories import runner as advisory_runner
from app.services.groups.store import Route
from app.services.notifications import card_lines, dispatcher
from app.services.notifications.events import NotificationEvent
from app.services.notifications.rules import evaluators

CC = "test_c306b"
NOW = datetime(2026, 12, 6, 12, 0, tzinfo=timezone.utc)
SUPER = users.Actor.system("superadmin")


async def _wipe() -> None:
    async with async_session() as s:
        await s.execute(delete(EventRow).where(EventRow.customer_code == CC))
        for model in (AuditEvent, NotificationGroup, CustomerNotificationChannel, TenantSitePlace):
            await s.execute(delete(model).where(model.customer_code == CC))
        await s.execute(delete(Customer).where(Customer.customer_code == CC))
        await s.commit()


@pytest.fixture(autouse=True)
async def _space():
    """Brighton (915/BRI and any company's BRX), Bicester (no pairs: its own warehouse BIC), London
    (915/LON); Amin, an Admin with a display name; one web app channel."""
    await _wipe()
    async with async_session() as s:
        s.add(Customer(customer_code=CC, display_name="C306b", timezone="Europe/London"))
        s.add_all([TenantSite(customer_code=CC, site_id="BRI", name="Brighton", sort_order=1),
                   TenantSite(customer_code=CC, site_id="BIC", name="Bicester", sort_order=2),
                   TenantSite(customer_code=CC, site_id="LON", name="London", sort_order=3)])
        await s.flush()
        s.add_all([TenantSitePlace(customer_code=CC, site_id="BRI", company="915", warehouse="BRI"),
                   TenantSitePlace(customer_code=CC, site_id="BRI", company=None, warehouse="BRX"),
                   TenantSitePlace(customer_code=CC, site_id="LON", company="915", warehouse="LON")])
        s.add(CustomerNotificationChannel(customer_code=CC, channel_type="teams", name="support", config={}))
        await s.commit()
        await users.create_user(s, CC, "u-amin", actor=SUPER, now=NOW, change=users.UserChange(
            display_name="Amin Talukder", role_code="admin", all_sites=True))
        await s.commit()
    yield
    await _wipe()


async def _scope(company, warehouse):
    async with async_session() as db:
        return await card_lines.scope_of_place(db, CC, company, warehouse)


# ==================================================== 1. one place


async def test_a_company_and_warehouse_name_the_site_they_belong_to():
    assert await _scope("915", "BRI") == "Company 915 · Brighton"
    assert await _scope("915", "BRX") == "Company 915 · Brighton"      # a pair for any company
    assert await _scope("915", "BIC") == "Company 915 · Bicester"      # a site that is its own warehouse


async def test_a_warehouse_with_no_site_is_shown_as_it_is_and_nothing_is_invented():
    assert await _scope("911", "BRI") == "Company 911 · Warehouse BRI"  # 911/BRI is not Brighton's pair
    assert await _scope("915", "XYZ") == "Company 915 · Warehouse XYZ"
    assert await _scope("915", None) == "Company 915"
    assert await _scope(None, None) is None


# ==================================================== 2. many places


async def test_a_digest_names_each_distinct_scope_five_at_most():
    async with async_session() as db:
        two = await card_lines.scope_of_places(db, CC, [("915", "BRI"), ("915", "BRI"), ("915", "LON"),
                                                        ("911", "BRI")])
        many = await card_lines.scope_of_places(db, CC, [("915", f"W{i}") for i in range(7)])
        none = await card_lines.scope_of_places(db, CC, [(None, None)])
    assert two == "Company 911 · Warehouse BRI; Company 915 · Brighton, London"
    assert many.startswith("Company 915 · Warehouse W0") and many.endswith("+2 more")
    assert none is None


# ==================================================== 3. the lines on the card


async def _finished(payload: dict) -> list[tuple[str, object]]:
    event = NotificationEvent(event_type="x", customer_code=CC, title="t", dedup_key=f"k:{uuid.uuid4()}",
                              payload=payload)
    async with async_session() as db:
        done = await card_lines.finish(db, event)
    return list(done.payload["facts"].items())


async def test_scope_comes_first_then_the_rule_owner_by_display_name_then_the_cards_own_facts():
    facts = await _finished({"facts": {"Method": "ConfirmPickLine"},
                             "card_scope": {"company": "915", "warehouse": "BRI"},
                             "card_by": {"label": "Rule owner", "object_id": "u-amin"}})
    assert facts == [("Scope", "Company 915 · Brighton"), ("Rule owner", "Amin Talukder"),
                     ("Method", "ConfirmPickLine")]


async def test_a_manual_run_says_run_by_and_an_ownerless_alert_says_source():
    assert (await _finished({"card_by": {"label": "Run by", "name": "Amin Talukder"}}))[0] == \
        ("Run by", "Amin Talukder")
    assert await _finished({}) == [("Source", "eSmart Eye")]


async def test_an_email_or_login_id_is_never_shown_as_a_name():
    facts = await _finished({"card_by": {"label": "Run by", "name": "amin@example.test"}})
    assert facts == [("Source", "eSmart Eye")]
    facts = await _finished({"card_by": {"label": "Rule owner", "object_id": "u-unknown"}})
    assert facts == [("Source", "eSmart Eye")]


async def test_a_groups_card_names_its_makers_and_a_group_without_one_is_ownerless():
    async with async_session() as db:
        made = NotificationGroup(customer_code=CC, name="Stock", topics=["advisory:stock"], min_severity="high",
                                 all_sites=True, created_by="u-amin")
        old = NotificationGroup(customer_code=CC, name="Old", topics=["advisory:stock"], min_severity="high",
                                all_sites=True, created_by=None)
        db.add_all([made, old])
        await db.commit()
        made_id, old_id = str(made.id), str(old.id)
    assert (await _finished({"card_by": {"label": "Rule owner", "group_ids": [made_id]}}))[0] == \
        ("Rule owner", "Amin Talukder")
    assert (await _finished({"card_by": {"label": "Rule owner", "group_ids": [old_id]}}))[0] == \
        ("Source", "eSmart Eye")


# ==================================================== 4. the builders give the hints


def test_a_transaction_card_names_its_own_company_and_warehouse():
    txn = SimpleNamespace(id=uuid.uuid4(), reqid="r1", customer_code=CC, status=LogTransactionStatus.error, method="M",
                          company="915", warehouse="LON", user_name="u", started_at=NOW, duration_ms=1,
                          error_text="boom", job_id=None, date=NOW.date())
    payload = evaluators.transaction_payload(txn)
    assert payload["card_scope"] == {"company": "915", "warehouse": "LON"}
    assert "card_by" not in payload  # a rule of the web app has no owner: "Source: eSmart Eye"


def test_an_issue_card_names_the_issues_company_and_site_and_its_groups():
    row = SimpleNamespace(id=uuid.uuid4(), agent="stock", severity="high", title="Fig 24 short", evidence=None,
                          impact=None, site_id="BRI", company="915", recommended=None, source={})
    event = advisory_runner.notification_for(row, CC, route=Route(group_ids=("g1",), group_names=("Stock",),
                                                                  channel_ids=("c1",)))
    assert event.payload["card_scope"] == {"company": "915", "site_ids": ["BRI"]}
    assert event.payload["card_by"] == {"label": "Rule owner", "group_ids": ["g1"]}


# ==================================================== 5. queued once, never changed


async def test_a_queued_web_error_card_keeps_its_lines_and_a_republish_changes_nothing():
    event = NotificationEvent(event_type="transaction_error", customer_code=CC, title="error",
                              dedup_key=f"txn-error:{uuid.uuid4()}",
                              payload={"facts": {"Method": "M"}, "card_scope": {"company": "915", "warehouse": "BRI"}})
    await dispatcher.enqueue(event)
    again = event.model_copy(update={"payload": {**event.payload, "card_scope": {"company": "915",
                                                                                "warehouse": "LON"}}})
    assert await dispatcher.enqueue(again) == []
    async with async_session() as db:
        row = await db.scalar(select(EventRow).where(EventRow.dedup_key == event.dedup_key))
    # the stored JSON keeps no key order, so the card's reader puts the two lines first
    assert card_lines.facts_of(row.payload)[:2] == [("Scope", "Company 915 · Brighton"), ("Source", "eSmart Eye")]
