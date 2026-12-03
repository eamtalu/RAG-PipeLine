"""Chunk 272 (slice 4 of the pin screen and access request plan, owner 3 Dec 2026): an approver
changes the role and the sites of a person's own request before approving it, and must give a
reason to decline it.

Pinned here
-----------
    changes       an access request's changes name only the role, the sites or all sites; a role
                  request's only the role; anything else, or an unknown role or site, is refused
                  and the request stays pending
    sites         choosing sites clears "all sites", choosing all sites clears the list, and
                  nothing chosen at all is refused
    decline       declining an access or role request needs a reason (owner Q3 a, 3 Dec 2026);
                  other kinds decline as before
"""
from __future__ import annotations

import uuid
from datetime import datetime, timezone

import pytest
from sqlalchemy import delete, select

from app.config.database import async_session
from app.persistence.models.access import AccessApproval, TeamsUserSite
from app.persistence.models.customer import Customer
from app.persistence.models.teams_binding import TeamsTenantBinding
from app.persistence.models.teams_notification import TeamsNotification
from app.persistence.models.tenant_site import TenantSite
from app.services.access import admin_commands
from app.services.access.authorization import records
from app.services.access.people import access_requests, users
from app.services.teams.command_outcome import Refused
from app.services.teams.contracts import Command, QuestionJob
from app.services.teams.mirror import InMemoryMirrorWriter

CC = "test_c272"
TENANT = "tenant-272"
NOW = datetime(2026, 12, 3, 10, 0, tzinfo=timezone.utc)
SUPER = users.Actor.system("superadmin")
JO = access_requests.Requester(object_id="u-jo", email="jo@cust272.example", name="Jo Bloggs")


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
        s.add(Customer(customer_code=CC, display_name="C272", timezone="Europe/London"))
        s.add_all([TenantSite(customer_code=CC, site_id="BRI", name="Brighton", sort_order=1),
                   TenantSite(customer_code=CC, site_id="LON", name="London", sort_order=2)])
        s.add(TeamsTenantBinding(tenant_id=TENANT, customer_code=CC, enabled=True,
                                 email_domains=["cust272.example"]))
        await s.commit()
        for oid, name, role in (("u-ada", "Ada Admin", "admin"), ("u-sue", "Sue Super", "supervisor")):
            await users.create_user(s, CC, oid, actor=SUPER, now=NOW, send_welcome=False,
                                    change=users.UserChange(display_name=name, role_code=role,
                                                            all_sites=True))
        await s.commit()
    yield
    await _wipe()


async def _submit(**over) -> AccessApproval:
    choice = access_requests.Choice(**{"role": "supervisor", "site_ids": ("BRI",),
                                       "all_sites": False, **over})
    async with async_session() as s:
        row = await access_requests.submit(s, CC, JO, choice, now=NOW)
        await s.commit()
        return row


async def _role_request() -> AccessApproval:
    async with async_session() as s:
        row = await access_requests.submit_role_request(s, CC, "u-sue", "ops_manager",
                                                        reason=None, now=NOW)
        await s.commit()
        return row


async def _decide(reference: str, *, approve: bool, changes=None, note=None) -> AccessApproval:
    async with async_session() as s:
        record = await records.access_record_for(s, CC, "u-ada")
        row = await access_requests.decide(s, CC, reference, record=record, approve=approve,
                                           changes=changes, note=note, now=NOW)
        await s.commit()
        return row


async def _status(reference: str) -> str:
    async with async_session() as s:
        return (await s.execute(select(AccessApproval.status).where(
            AccessApproval.customer_code == CC, AccessApproval.reference == reference))).scalar_one()


async def _jo_sites() -> tuple[bool, list[str]]:
    async with async_session() as s:
        jo = await users.get_user(s, CC, "u-jo")
        sites = sorted((await s.execute(select(TeamsUserSite.site_id)
                                        .where(TeamsUserSite.user_id == jo.id))).scalars())
        return jo.all_sites, sites


# ==================================================== 1. what an approver may change


@pytest.mark.parametrize("changes, words", [
    ({"email": "max@cust272.example"}, "only the role and the sites"),
    ({"object_id": "u-max"}, "only the role and the sites"),
    ({"role": "pilot"}, "unknown role"),
    ({"site_ids": ["XXX"]}, "unknown site"),
    ({"site_ids": [], "all_sites": False}, "at least one site"),
])
async def test_an_access_requests_changes_are_checked_before_anything_is_decided(changes, words):
    row = await _submit()
    with pytest.raises(ValueError, match=words):
        await _decide(row.reference, approve=True, changes=changes)
    assert await _status(row.reference) == "pending"


async def test_choosing_all_sites_grants_every_site():
    row = await _submit()
    await _decide(row.reference, approve=True, changes={"all_sites": True})
    assert await _jo_sites() == (True, [])


async def test_choosing_sites_on_an_all_sites_request_narrows_it():
    row = await _submit(site_ids=(), all_sites=True)
    await _decide(row.reference, approve=True, changes={"site_ids": ["LON"]})
    assert await _jo_sites() == (False, ["LON"])


async def test_a_role_requests_changes_name_only_the_role():
    row = await _role_request()
    with pytest.raises(ValueError, match="only the role"):
        await _decide(row.reference, approve=True, changes={"site_ids": ["BRI"]})
    await _decide(row.reference, approve=True, changes={"role": "shift_lead"})
    async with async_session() as s:
        assert (await users.get_user(s, CC, "u-sue")).role_code == "shift_lead"


# ==================================================== 2. declining needs a reason


@pytest.mark.parametrize("note", [None, "", "   "])
async def test_declining_an_access_request_needs_a_reason(note):
    row = await _submit()
    with pytest.raises(ValueError, match="reason"):
        await _decide(row.reference, approve=False, note=note)
    assert await _status(row.reference) == "pending"
    declined = await _decide(row.reference, approve=False, note="Brighton only for agency staff")
    assert (declined.status, declined.note) == ("declined", "Brighton only for agency staff")


async def test_declining_a_role_request_needs_a_reason():
    row = await _role_request()
    with pytest.raises(ValueError, match="reason"):
        await _decide(row.reference, approve=False)


async def test_a_decline_without_a_reason_by_command_is_refused_and_says_why():
    row = await _submit()
    job = QuestionJob(job_id=f"j-{uuid.uuid4()}", tenant_id=TENANT, customer_code=CC,
                      conversation_id="c", sender_object_id="u-ada", sender_name="Ada Admin",
                      question="admin: access_decide", source="tab",
                      command=Command(kind="access_decide", by="Ada",
                                      payload={"reference": row.reference, "approve": False}))
    with pytest.raises(Refused, match="reason"):
        await admin_commands.run(job, mirror=InMemoryMirrorWriter(), now=NOW)
    assert await _status(row.reference) == "pending"
