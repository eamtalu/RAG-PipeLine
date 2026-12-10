"""Chunk 328 (owner, 10 Dec 2026): a person whose access request was approved and who was later
deleted must not be held on "Loading your access..." for ever.

Before: deletion withdrew only pending requests, so the approved one stayed approved, and the edge
mirror wrote it back every cycle; the Teams page read "approved" while /me had no record and
waited for ever. Now deletion ends the approved request (status `ended`, when and by whom), the
person reads `ended` and may ask again, and the mirror never hands the edge an approved request
for someone without a user row.
"""
from __future__ import annotations

import importlib.util
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from sqlalchemy import delete, select

from app.config.database import async_session
from app.persistence.models.access import APPROVAL_STATUSES, AccessApproval, AuditEvent, TeamsUser
from app.persistence.models.customer import Customer
from app.persistence.models.teams_binding import TeamsTenantBinding
from app.persistence.models.teams_notification import TeamsNotification
from app.persistence.models.tenant_site import TenantSite
from app.services.access import admin_commands
from app.services.access import edge_mirror as access_mirror
from app.services.access.authorization import records
from app.services.access.people import access_requests, users
from app.services.teams.contracts import Command, QuestionJob
from app.services.teams.mirror import InMemoryMirrorWriter

CC = "test_c328"
TENANT = "tenant-328"
NOW = datetime(2026, 12, 3, 15, 0, tzinfo=timezone.utc)
LATER = NOW + timedelta(days=1)
SUPER = users.Actor.system("superadmin")
PAT = access_requests.Requester(object_id="u-pat", email="pat@cust328.example", name="Pat Example")
REQUEST_KEY = (f"EYE#{CC}", "REQUEST#u-pat")


async def _wipe() -> None:
    async with async_session() as s:
        for model in (TeamsNotification, AccessApproval, AuditEvent):
            await s.execute(delete(model).where(model.customer_code == CC))
        await s.execute(delete(TeamsTenantBinding).where(TeamsTenantBinding.customer_code == CC))
        await s.execute(delete(Customer).where(Customer.customer_code == CC))
        await s.commit()


@pytest.fixture(autouse=True)
async def _customer():
    await _wipe()
    async with async_session() as s:
        s.add(Customer(customer_code=CC, display_name="C328", timezone="Europe/London"))
        s.add(TenantSite(customer_code=CC, site_id="BRI", name="Brighton", sort_order=1))
        s.add(TeamsTenantBinding(tenant_id=TENANT, customer_code=CC, enabled=True,
                                 email_domains=["cust328.example"]))
        await s.commit()
        await users.create_user(s, CC, "u-ada", actor=SUPER, now=NOW, send_welcome=False,
                                change=users.UserChange(display_name="Ada Admin",
                                                        role_code="admin", all_sites=True))
        await s.commit()
    yield
    await _wipe()


def _job(kind: str, payload: dict) -> QuestionJob:
    return QuestionJob(job_id=f"j-{kind}", tenant_id=TENANT, customer_code=CC,
                       conversation_id="c", sender_object_id="u-ada", sender_name="Ada Admin",
                       question=f"admin: {kind}", source="tab",
                       command=Command(kind=kind, by="u-ada", payload=payload))


async def _approved_request() -> str:
    """Pat asks for access and Ada approves it, which creates Pat's user (USR-n approved)."""
    async with async_session() as s:
        row = await access_requests.submit(
            s, CC, PAT, access_requests.Choice(role="admin", all_sites=True), now=NOW)
        await s.commit()
        reference = row.reference
    async with async_session() as s:
        ada = await records.access_record_for(s, CC, "u-ada")
        await access_requests.decide(s, CC, reference, record=ada, approve=True, now=NOW)
        await s.commit()
    return reference


async def _delete_pat(mirror: InMemoryMirrorWriter | None = None) -> None:
    await admin_commands.run(_job("access_deactivate_user", {"object_id": "u-pat"}),
                             mirror=mirror or InMemoryMirrorWriter(), now=LATER)
    await admin_commands.run(_job("access_delete_user", {"object_id": "u-pat"}),
                             mirror=mirror or InMemoryMirrorWriter(), now=LATER)


async def _request_row(reference: str) -> AccessApproval:
    async with async_session() as s:
        return (await s.execute(select(AccessApproval).where(
            AccessApproval.customer_code == CC,
            AccessApproval.reference == reference))).scalar_one()


async def _mirror() -> InMemoryMirrorWriter:
    mirror = InMemoryMirrorWriter()
    async with async_session() as s:
        await access_mirror.mirror_customer(s, mirror, CC, now=LATER)
    return mirror


def test_ended_is_one_of_the_request_statuses():
    assert "ended" in APPROVAL_STATUSES


async def test_deleting_a_person_ends_their_approved_request_with_when_and_by_whom():
    reference = await _approved_request()
    await _delete_pat()
    row = await _request_row(reference)
    assert (row.status, row.decided_by, row.decided_at) == ("ended", "u-ada", LATER)


async def test_the_deleted_person_reads_ended_and_may_ask_again():
    await _approved_request()
    await _delete_pat()
    async with async_session() as s:
        state = await access_requests.state_for(s, CC, "u-pat", now=LATER)
    assert state["status"] == "ended"
    assert state["decided_at"] == LATER.isoformat()
    async with async_session() as s:
        again = await access_requests.submit(
            s, CC, PAT, access_requests.Choice(role="admin", all_sites=True), now=LATER)
        await s.commit()
    assert again.status == "pending"


async def test_the_edge_reads_ended_for_the_deleted_person_not_approved():
    await _approved_request()
    await _delete_pat()
    written = (await _mirror()).items[REQUEST_KEY]
    assert json.loads(written.payload_json)["status"] == "ended"


async def test_the_mirror_never_hands_the_edge_an_approved_request_without_a_user():
    # the state Matrix was in: approved, then the user row gone by an older deletion
    await _approved_request()
    async with async_session() as s:
        await s.execute(delete(TeamsUser).where(TeamsUser.customer_code == CC,
                                                TeamsUser.object_id == "u-pat"))
        await s.commit()
    mirror = InMemoryMirrorWriter()
    await mirror.put(access_mirror.envelope("access_request", CC, payload={"status": "approved"},
                                            as_of="x", now=0, user_id="u-pat"))
    async with async_session() as s:
        await access_mirror.mirror_customer(s, mirror, CC, now=LATER)
    assert REQUEST_KEY not in mirror.items


async def test_an_approved_request_of_a_present_person_still_reaches_the_edge():
    await _approved_request()
    written = (await _mirror()).items[REQUEST_KEY]
    assert json.loads(written.payload_json)["status"] == "approved"


async def test_the_repair_ends_approved_requests_whose_person_is_gone_and_nothing_else():
    reference = await _approved_request()
    async with async_session() as s:
        await s.execute(delete(TeamsUser).where(TeamsUser.customer_code == CC,
                                                TeamsUser.object_id == "u-pat"))
        sam = access_requests.Requester(object_id="u-sam", email="sam@cust328.example",
                                        name="Sam Example")
        kept = await access_requests.submit(
            s, CC, sam, access_requests.Choice(role="admin", all_sites=True), now=NOW)
        await s.commit()
        kept_reference = kept.reference
    migration = _load_migration()
    async with async_session() as s:
        await s.run_sync(lambda sync: migration.end_orphaned_approved_requests(sync.connection()))
        await s.commit()
    assert (await _request_row(reference)).status == "ended"
    assert (await _request_row(kept_reference)).status == "pending"


def _load_migration():
    path = next(Path("alembic/versions").glob("*_end_approved_requests_of_deleted_people.py"))
    spec = importlib.util.spec_from_file_location("chunk328_migration", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module
