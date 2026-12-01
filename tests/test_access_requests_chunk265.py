"""Chunk 265 (slice 1 of the pin screen and access request plan, 1 Dec 2026): a person without
access asks for it themselves, and someone who may create users approves, changes or declines.

The owner's decisions: anyone whose email is in the customer's domains may ask; they choose any
of the customer's sites and any role, Admin included ("make it easy for anyone"); only people
with "Create & edit users" allowed decide (Admin, Ops manager); a request waits 7 days; the
approver may change the role and the sites; approval creates the user and rings their bell.

Pinned here
-----------
    sent          one pending `access_request` approval (USR-n) per person, 7 days, audited by
                  the queue;
                  asking again while one is pending hands back the same request
    refused       an email outside the customer's domains, a person who already has a user, an
                  unknown role or site
    withdrawn     by the person who asked, only while pending
    decided       only by `manage_users` allowed; approval with changes creates the user with
                  the approver's role and sites and queues "Your eSmart Eye access is approved";
                  a declined request keeps its reason and the person may ask again
    expired       after 7 days unanswered
    edge row      REQUEST#<object id> tells the person their request's state, without a record
    commands      access_self_request and access_request_withdraw come from a person with no
                  record; someone with a record cannot use them
"""
from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import delete, select

from app.config.database import async_session
from app.persistence.models.access import AccessApproval, TeamsUserSite
from app.persistence.models.customer import Customer
from app.persistence.models.teams_binding import TeamsTenantBinding
from app.persistence.models.teams_notification import TeamsNotification
from app.persistence.models.tenant_site import TenantSite
from app.services.access import admin_commands, audit
from app.services.access import edge_mirror as access_mirror
from app.services.access.authorization import records
from app.services.access.people import access_requests, approvals, users
from app.services.teams.command_outcome import Refused
from app.services.teams.contracts import Command, QuestionJob
from app.services.teams.mirror import InMemoryMirrorWriter

CC = "test_c265"
TENANT = "tenant-265"
NOW = datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc)
SUPER = users.Actor.system("superadmin")
JO = access_requests.Requester(object_id="u-jo", email="jo@cust265.example", name="Jo Bloggs")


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
        s.add(Customer(customer_code=CC, display_name="C265", timezone="Europe/London"))
        s.add_all([TenantSite(customer_code=CC, site_id="BRI", name="Brighton", sort_order=1),
                   TenantSite(customer_code=CC, site_id="LON", name="London", sort_order=2)])
        s.add(TeamsTenantBinding(tenant_id=TENANT, customer_code=CC, enabled=True,
                                 email_domains=["cust265.example"]))
        await s.commit()
        for oid, name, role in (("u-ada", "Ada Admin", "admin"), ("u-oli", "Oli Ops", "ops_manager"),
                                ("u-sue", "Sue Super", "supervisor")):
            await users.create_user(s, CC, oid, actor=SUPER, now=NOW, send_welcome=False,
                                    change=users.UserChange(display_name=name, role_code=role,
                                                            all_sites=True))
        await s.commit()
    yield
    await _wipe()


def _choice(**over) -> access_requests.Choice:
    return access_requests.Choice(**{"role": "supervisor", "site_ids": ("BRI",), "all_sites": False,
                                     "reason": "I run the Brighton night shift", **over})


async def _submit(requester=JO, choice=None, now=NOW) -> AccessApproval:
    async with async_session() as s:
        row = await access_requests.submit(s, CC, requester, choice or _choice(), now=now)
        await s.commit()
        return row


async def _state(object_id: str = JO.object_id, now=NOW) -> dict | None:
    async with async_session() as s:
        return await access_requests.state_for(s, CC, object_id, now=now)


# ==================================================== 1. sending a request


async def test_a_person_in_the_customers_domain_sends_one_request_that_waits_seven_days():
    row = await _submit()
    assert row.kind == "access_request" and row.reference.startswith("USR-")
    assert row.status == "pending" and row.expires_at == NOW + timedelta(days=7)
    assert row.requested_by == "u-jo" and row.requested_via == "self"
    assert row.payload == {"object_id": "u-jo", "email": "jo@cust265.example",
                           "display_name": "Jo Bloggs", "role": "supervisor", "site_ids": ["BRI"],
                           "all_sites": False}
    assert row.detail == "I run the Brighton night shift"
    assert row.title == "Access: Jo Bloggs"
    async with async_session() as s:
        events = await audit.recent_events(s, CC, limit=5)
    assert any(e.action == "approval.requested.access_request" for e in events)
    assert await _state() == {"reference": row.reference, "status": "pending", "role": "supervisor",
                              "role_name": "Supervisor", "site_ids": ["BRI"], "all_sites": False,
                              "note": None, "expires_at": row.expires_at.isoformat(),
                              "decided_at": None}


async def test_asking_again_while_pending_hands_back_the_same_request():
    first = await _submit()
    again = await _submit(choice=_choice(role="admin"))
    assert again.reference == first.reference
    async with async_session() as s:
        rows = list((await s.execute(
            select(AccessApproval).where(AccessApproval.customer_code == CC))).scalars())
    assert len(rows) == 1


async def test_any_role_may_be_asked_for_admin_included_and_all_sites():
    row = await _submit(choice=_choice(role="admin", site_ids=(), all_sites=True))
    assert row.payload["role"] == "admin" and row.payload["all_sites"] is True


@pytest.mark.parametrize("requester, choice, words", [
    (access_requests.Requester("u-x", "x@elsewhere.example", "X"), None, "outside"),
    (access_requests.Requester("u-x", None, "X"), None, "outside"),
    (access_requests.Requester("u-ada", "ada@cust265.example", "Ada"), None, "already"),
    (JO, _choice(role="pilot"), "unknown role"),
    (JO, _choice(site_ids=("MAN",)), "unknown site"),
    (JO, _choice(site_ids=(), all_sites=False), "site"),
])
async def test_what_is_refused(requester, choice, words):
    with pytest.raises(ValueError, match=words):
        await _submit(requester, choice)


# ==================================================== 2. withdrawing


async def test_the_person_withdraws_their_own_pending_request():
    row = await _submit()
    async with async_session() as s:
        await access_requests.withdraw(s, CC, JO, now=NOW + timedelta(minutes=5))
        await s.commit()
        with pytest.raises(ValueError, match="no pending request"):
            await access_requests.withdraw(s, CC, JO, now=NOW)
    assert (await _state())["status"] == "withdrawn"
    assert (await _state())["reference"] == row.reference


# ==================================================== 3. deciding


async def _decide(reference: str, *, by: str, approve: bool, changes=None, note=None, now=NOW):
    async with async_session() as s:
        record = await records.access_record_for(s, CC, by)
        row = await access_requests.decide(s, CC, reference, record=record, approve=approve,
                                           changes=changes, note=note, now=now)
        await s.commit()
        return row


async def test_only_someone_who_may_create_users_decides():
    row = await _submit()
    with pytest.raises(ValueError, match="Create & edit users"):
        await _decide(row.reference, by="u-sue", approve=True)
    await _decide(row.reference, by="u-oli", approve=True)


async def test_approval_with_changes_creates_the_user_as_changed_and_rings_their_bell():
    row = await _submit()
    later = NOW + timedelta(hours=2)
    await _decide(row.reference, by="u-ada", approve=True,
                  changes={"role": "shift_lead", "site_ids": ["BRI", "LON"]}, now=later)
    async with async_session() as s:
        jo = await users.get_user(s, CC, "u-jo")
        sites = sorted((await s.execute(select(TeamsUserSite.site_id)
                                        .where(TeamsUserSite.user_id == jo.id))).scalars())
        bells = list((await s.execute(select(TeamsNotification).where(
            TeamsNotification.customer_code == CC))).scalars())
    assert (jo.status, jo.role_code, jo.email, jo.display_name) == ("active", "shift_lead",
                                                                     "jo@cust265.example", "Jo Bloggs")
    assert sites == ["BRI", "LON"]
    [bell] = bells
    # the occasion; the edge words it ("Your eSmart Eye access is approved", chunk 269)
    assert (bell.kind, bell.object_id, bell.title) == ("user_welcome", "u-jo", "approved")
    state = await _state(now=later)
    assert state["status"] == "approved" and state["role"] == "shift_lead"
    assert state["site_ids"] == ["BRI", "LON"]


async def test_a_declined_request_keeps_its_reason_and_the_person_may_ask_again():
    row = await _submit()
    await _decide(row.reference, by="u-ada", approve=False, note="Ask your manager first")
    state = await _state()
    assert state["status"] == "declined" and state["note"] == "Ask your manager first"
    again = await _submit(now=NOW + timedelta(hours=1))
    assert again.reference != row.reference and again.status == "pending"


async def test_an_unanswered_request_expires_after_seven_days():
    await _submit()
    async with async_session() as s:
        assert await approvals.expire_once(s, now=NOW + timedelta(days=7, minutes=1)) >= 1
    assert (await _state())["status"] == "expired"


# ==================================================== 4. what the edge reads


async def test_the_edge_gets_one_row_per_person_who_asked():
    row = await _submit()
    mirror = InMemoryMirrorWriter()
    async with async_session() as s:
        await access_mirror.mirror_customer(s, mirror, CC, now=NOW)
    written = mirror.items[(f"EYE#{CC}", "REQUEST#u-jo")]
    payload = json.loads(written.payload_json)
    assert payload["reference"] == row.reference and payload["status"] == "pending"
    assert "jo@cust265.example" not in written.payload_json  # the email never goes to the edge


# ==================================================== 5. the commands


def _job(sender: str, kind: str, payload: dict) -> QuestionJob:
    return QuestionJob(job_id=f"j-{uuid.uuid4()}", tenant_id=TENANT, customer_code=CC,
                       conversation_id="c", sender_object_id=sender, sender_name="Jo Bloggs",
                       question=f"admin: {kind}", source="tab",
                       command=Command(kind=kind, by="Jo", payload=payload))


async def test_a_person_without_a_record_sends_and_withdraws_by_command():
    mirror = InMemoryMirrorWriter()
    sent = await admin_commands.run(_job("u-jo", "access_self_request", {
        "email": "jo@cust265.example", "role": "supervisor", "site_ids": ["BRI"],
        "reason": "night shift"}), mirror=mirror, now=NOW)
    assert sent.text.startswith("request sent · USR-")
    assert (f"EYE#{CC}", "REQUEST#u-jo") in mirror.items
    gone = await admin_commands.run(_job("u-jo", "access_request_withdraw", {}), mirror=mirror, now=NOW)
    assert gone.text.startswith("request withdrawn · USR-")


async def test_someone_with_a_record_cannot_send_a_self_request():
    with pytest.raises(Refused, match="already"):
        await admin_commands.run(_job("u-sue", "access_self_request", {
            "email": "sue@cust265.example", "role": "admin", "site_ids": ["BRI"]}),
            mirror=InMemoryMirrorWriter(), now=NOW)


async def test_deciding_an_access_request_by_command_needs_create_and_edit_users():
    row = await _submit()
    approve = {"reference": row.reference, "approve": True}
    with pytest.raises(Refused):
        await admin_commands.run(_job("u-sue", "access_decide", approve),
                                 mirror=InMemoryMirrorWriter(), now=NOW)
    done = await admin_commands.run(_job("u-oli", "access_decide", approve),
                                    mirror=InMemoryMirrorWriter(), now=NOW)
    assert done.text.startswith(f"approved {row.reference}")


# ==================================================== 6. asking for another role (chunk 270)
# Owner's decision of 1 Dec 2026: someone who already has access can ask for more sites (the existing
# add_sites request) or another role. A role request is decided like an access request: only by
# Create & edit users allowed, so nobody asks their way to Admin past someone who cannot manage users.


async def _role_request(object_id="u-sue", role="ops_manager", now=NOW):
    async with async_session() as s:
        row = await access_requests.submit_role_request(s, CC, object_id, role, reason="covering", now=now)
        await s.commit()
        return row


async def test_a_person_asks_for_another_role_and_one_pending_request_is_kept():
    row = await _role_request()
    assert row.kind == "role_request" and row.reference.startswith("USR-")
    assert row.payload == {"object_id": "u-sue", "role": "ops_manager"}
    assert row.title == "Role: Sue Super → Ops manager" and row.detail == "covering"
    assert (await _role_request(role="admin")).reference == row.reference


@pytest.mark.parametrize("object_id, role, words", [
    ("u-sue", "supervisor", "already"), ("u-sue", "pilot", "unknown role"), ("u-nobody", "admin", "no active"),
])
async def test_what_a_role_request_refuses(object_id, role, words):
    with pytest.raises(ValueError, match=words):
        await _role_request(object_id, role)


async def test_a_role_request_is_decided_by_create_and_edit_users_and_changes_the_role():
    row = await _role_request()
    with pytest.raises(ValueError, match="Create & edit users"):
        await _decide(row.reference, by="u-sue", approve=True)
    await _decide(row.reference, by="u-ada", approve=True)
    async with async_session() as s:
        assert (await users.get_user(s, CC, "u-sue")).role_code == "ops_manager"


async def test_asking_for_a_role_by_command():
    done = await admin_commands.run(_job("u-sue", "access_request", {"role": "ops_manager"}),
                                    mirror=InMemoryMirrorWriter(), now=NOW)
    assert done.text.startswith("requested · USR-")
