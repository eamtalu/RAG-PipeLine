"""Chunk 273 (slice 5 of the pin screen and access request plan, owner 1 and 3 Dec 2026): the
in-app bell. Each person with access gets one edge row of what needs them or concerns them,
built from small sources so a new kind of item is one new source, not a new screen.

Pinned here
-----------
    waiting      someone who may create users (allowed outright) sees each pending access or role
                 request of another person, worded for them, opening Approvals; nobody sees their
                 own request as waiting, and people without the right see none
    decided      a person sees the outcome of their own role request, and of the access request
                 that made them a user, for 14 days: approved, or declined with the reason
    order        newest first, at most 20
    edge row     USER#<object id>#INBOX for every active person, empty when nothing is there,
                 never for a deactivated person; no email in it
    seen         the person's preferences remember when they last opened the bell
                 (app.inbox_seen_at), so the count is of items newer than that
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import delete

from app.config.database import async_session
from app.persistence.models.access import AccessApproval
from app.persistence.models.customer import Customer
from app.persistence.models.teams_binding import TeamsTenantBinding
from app.persistence.models.teams_notification import TeamsNotification
from app.persistence.models.tenant_site import TenantSite
from app.services.access import edge_mirror as access_mirror
from app.services.access.authorization import records
from app.services.access.people import access_requests, users
from app.services.preferences.areas import App
from app.services.access import inbox
from app.services.teams.mirror import InMemoryMirrorWriter

CC = "test_c273"
TENANT = "tenant-273"
NOW = datetime(2026, 12, 3, 10, 0, tzinfo=timezone.utc)
SUPER = users.Actor.system("superadmin")
JO = access_requests.Requester(object_id="u-jo", email="jo@cust273.example", name="Jo Bloggs")


async def _wipe() -> None:
    async with async_session() as s:
        for model in (TeamsNotification, AccessApproval):
            await s.execute(delete(model).where(model.customer_code == CC))
        await s.execute(delete(TeamsTenantBinding).where(TeamsTenantBinding.customer_code == CC))
        await s.execute(delete(Customer).where(Customer.customer_code == CC))
        await s.commit()


@pytest.fixture(autouse=True)
async def _customer():
    await _wipe()
    async with async_session() as s:
        s.add(Customer(customer_code=CC, display_name="C273", timezone="Europe/London"))
        s.add_all([TenantSite(customer_code=CC, site_id="BRI", name="Brighton", sort_order=1),
                   TenantSite(customer_code=CC, site_id="LON", name="London", sort_order=2)])
        s.add(TeamsTenantBinding(tenant_id=TENANT, customer_code=CC, enabled=True,
                                 email_domains=["cust273.example"]))
        await s.commit()
        for oid, name, role in (("u-ada", "Ada Admin", "admin"), ("u-oli", "Oli Ops", "ops_manager"),
                                ("u-sue", "Sue Super", "supervisor")):
            await users.create_user(s, CC, oid, actor=SUPER, now=NOW, send_welcome=False,
                                    change=users.UserChange(display_name=name, role_code=role,
                                                            all_sites=True))
        await s.commit()
    yield
    await _wipe()


async def _access_request(now=NOW) -> AccessApproval:
    async with async_session() as s:
        row = await access_requests.submit(s, CC, JO, access_requests.Choice(
            role="supervisor", site_ids=("BRI",)), now=now)
        await s.commit()
        return row


async def _role_request(now=NOW) -> AccessApproval:
    async with async_session() as s:
        row = await access_requests.submit_role_request(s, CC, "u-sue", "ops_manager",
                                                        reason=None, now=now)
        await s.commit()
        return row


async def _decide(reference: str, *, approve: bool, note=None, by="u-ada", now=NOW):
    async with async_session() as s:
        record = await records.access_record_for(s, CC, by)
        await access_requests.decide(s, CC, reference, record=record, approve=approve,
                                     note=note, now=now)
        await s.commit()


async def _items(object_id: str, now=NOW) -> list[dict]:
    async with async_session() as s:
        return await inbox.items_for(s, CC, object_id, now=now)


# ==================================================== 1. requests waiting for a decider


async def test_someone_who_may_create_users_sees_each_request_waiting_for_them():
    access = await _access_request()
    role = await _role_request(now=NOW + timedelta(minutes=5))
    [newer, older] = await _items("u-ada", now=NOW + timedelta(minutes=10))
    assert newer == {"id": f"waiting:{role.reference}", "kind": "request_waiting",
                     "title": "Sue Super asks to be Ops manager", "line": None,
                     "at": (NOW + timedelta(minutes=5)).isoformat(), "opens": "approvals"}
    assert older["id"] == f"waiting:{access.reference}"
    assert (older["title"], older["line"]) == ("Jo Bloggs asks for access", "Supervisor · Brighton")
    assert [i["id"] for i in await _items("u-oli", now=NOW + timedelta(minutes=10))] == [
        newer["id"], older["id"]]


async def test_nobody_sees_their_own_request_as_waiting_and_without_the_right_none():
    await _access_request()
    await _role_request()
    assert await _items("u-sue") == []


async def test_a_decided_request_stops_waiting():
    access = await _access_request()
    await _decide(access.reference, approve=False, note="agency staff only")
    assert await _items("u-ada") == []


# ==================================================== 2. a person's own outcomes


async def test_a_person_sees_how_their_role_request_was_decided_with_the_reason():
    role = await _role_request()
    later = NOW + timedelta(hours=1)
    await _decide(role.reference, approve=False, note="We have two Ops managers", now=later)
    [item] = await _items("u-sue", now=later)
    assert item == {"id": f"decided:{role.reference}", "kind": "request_decided",
                    "title": "Your request to be Ops manager was declined",
                    "line": "We have two Ops managers", "at": later.isoformat(), "opens": None}


async def test_an_approved_access_request_greets_the_new_user():
    access = await _access_request()
    await _decide(access.reference, approve=True)
    [item] = await _items("u-jo")
    assert (item["kind"], item["title"]) == ("request_decided", "Your eSmart Eye access was approved")
    assert item["line"] == "Supervisor · Brighton"


async def test_an_outcome_shows_for_fourteen_days():
    role = await _role_request()
    await _decide(role.reference, approve=True)
    assert len(await _items("u-sue", now=NOW + timedelta(days=13))) == 1
    assert await _items("u-sue", now=NOW + timedelta(days=15)) == []


# ==================================================== 3. order and the edge row


def test_the_newest_twenty_come_first():
    made = [inbox.InboxItem(id=f"x:{n}", kind="request_waiting", title=str(n), line=None,
                            at=NOW + timedelta(minutes=n), opens=None) for n in range(25)]
    picked = inbox.newest_first(made)
    assert len(picked) == inbox.MAX_ITEMS == 20 and picked[0].title == "24" and picked[-1].title == "5"


async def test_every_active_person_gets_an_inbox_row_and_a_deactivated_one_none():
    await _access_request()
    async with async_session() as s:
        await users.update_user(s, CC, "u-oli", change=users.UserChange(status="deactivated"),
                                actor=SUPER, now=NOW)
        await s.commit()
    mirror = InMemoryMirrorWriter()
    async with async_session() as s:
        await access_mirror.mirror_customer(s, mirror, CC, now=NOW)
    rows = {sk: json.loads(env.payload_json) for (_, sk), env in mirror.items.items()
            if sk.endswith("#INBOX")}
    assert set(rows) == {"USER#u-ada#INBOX", "USER#u-sue#INBOX"}
    assert [i["title"] for i in rows["USER#u-ada#INBOX"]["items"]] == ["Jo Bloggs asks for access"]
    assert rows["USER#u-sue#INBOX"] == {"items": []}
    assert "jo@cust273.example" not in json.dumps(rows)


def test_the_preferences_remember_when_the_bell_was_last_opened():
    assert App(inbox_seen_at="2026-12-03T10:00:00+00:00").inbox_seen_at.startswith("2026-12-03")
    assert App().inbox_seen_at is None
