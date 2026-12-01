"""Chunk 271 (owner's decision of 1 Dec 2026, Q1 a): nobody decides their own request, and no
change made from the app leaves a customer with nobody who can create and edit users.

Why: on 1 Dec the owner, the only Admin of tmp-live, approved their own request to become a
Supervisor; nobody could manage people any more and only a developer could repair it.

Pinned here
-----------
    own request     refused for every kind, at the one place decisions pass through
    last manager    a role change, deactivation, capability override or matrix change that would
                    leave nobody with "Create & edit users" allowed is refused and rolled back;
                    the same change passes while another person keeps the right
    counting        only active people with the right allowed outright count; an invite does not
"""
from __future__ import annotations

import uuid
from datetime import datetime, timezone

import pytest
from sqlalchemy import delete

from app.config.database import async_session
from app.persistence.models.access import AccessApproval
from app.persistence.models.customer import Customer
from app.persistence.models.teams_binding import TeamsTenantBinding
from app.persistence.models.teams_notification import TeamsNotification
from app.persistence.models.tenant_site import TenantSite
from app.services.access import admin_commands
from app.services.access.authorization import records
from app.services.access.people import access_requests, approvals, users
from app.services.teams.command_outcome import Refused
from app.services.teams.contracts import Command, QuestionJob
from app.services.teams.mirror import InMemoryMirrorWriter

CC = "test_c271"
TENANT = "tenant-271"
NOW = datetime(2026, 12, 1, 20, 0, tzinfo=timezone.utc)
SUPER = users.Actor.system("superadmin")
LAST_MANAGER = "nobody who can create and edit users"


async def _wipe() -> None:
    async with async_session() as s:
        for model in (TeamsNotification, AccessApproval):
            await s.execute(delete(model).where(model.customer_code == CC))
        await s.execute(delete(TeamsTenantBinding).where(TeamsTenantBinding.customer_code == CC))
        await s.execute(delete(Customer).where(Customer.customer_code == CC))
        await s.commit()


async def _add(oid: str, name: str, role: str) -> None:
    async with async_session() as s:
        await users.create_user(s, CC, oid, actor=SUPER, now=NOW, send_welcome=False,
                                change=users.UserChange(display_name=name, role_code=role,
                                                        all_sites=True))
        await s.commit()


@pytest.fixture(autouse=True)
async def _customer():
    # Ada is the only person who may create users; Sue is a Supervisor ("with approval")
    await _wipe()
    async with async_session() as s:
        s.add(Customer(customer_code=CC, display_name="C271", timezone="Europe/London"))
        s.add(TenantSite(customer_code=CC, site_id="BRI", name="Brighton", sort_order=1))
        s.add(TeamsTenantBinding(tenant_id=TENANT, customer_code=CC, enabled=True,
                                 email_domains=["cust271.example"]))
        await s.commit()
    await _add("u-ada", "Ada Admin", "admin")
    await _add("u-sue", "Sue Super", "supervisor")
    yield
    await _wipe()


def _job(sender: str, kind: str, payload: dict) -> QuestionJob:
    return QuestionJob(job_id=f"j-{uuid.uuid4()}", tenant_id=TENANT, customer_code=CC,
                       conversation_id="c", sender_object_id=sender, sender_name=sender,
                       question=f"admin: {kind}", source="tab",
                       command=Command(kind=kind, by=sender, payload=payload))


async def _run(sender: str, kind: str, payload: dict):
    return await admin_commands.run(_job(sender, kind, payload), mirror=InMemoryMirrorWriter(), now=NOW)


async def _role_of(oid: str) -> tuple[str, str]:
    async with async_session() as s:
        user = await users.get_user(s, CC, oid)
        return user.role_code, user.status


# ==================================================== 1. nobody decides their own request


async def test_a_person_cannot_approve_their_own_role_request():
    async with async_session() as s:
        row = await access_requests.submit_role_request(s, CC, "u-ada", "supervisor", reason=None, now=NOW)
        await s.commit()
    with pytest.raises(Refused, match="your own request"):
        await _run("u-ada", "access_decide", {"reference": row.reference, "approve": True})
    assert await _role_of("u-ada") == ("admin", "active")


async def test_a_person_cannot_decide_their_own_request_of_any_kind():
    # the queue itself refuses, so no caller can skip the rule
    async with async_session() as s:
        row = await approvals.request(s, CC, kind="add_sites", requested_by="u-ada",
                                      requested_by_name="Ada Admin", requested_via="self",
                                      title="Sites: Ada Admin", payload={"site_ids": ["BRI"]}, now=NOW)
        await s.commit()
        with pytest.raises(ValueError, match="your own request"):
            await approvals.decide(s, CC, row.reference, approve=False, decided_by="u-ada",
                                   decided_by_name="Ada Admin", now=NOW)


async def test_another_manager_approves_and_the_requester_steps_down():
    await _add("u-bea", "Bea Admin", "admin")
    async with async_session() as s:
        row = await access_requests.submit_role_request(s, CC, "u-ada", "supervisor", reason=None, now=NOW)
        await s.commit()
    done = await _run("u-bea", "access_decide", {"reference": row.reference, "approve": True})
    assert done.text.startswith(f"approved {row.reference}")
    assert await _role_of("u-ada") == ("supervisor", "active")


# ==================================================== 2. the last manager is kept


@pytest.mark.parametrize("kind, payload, words", [
    ("access_set_user", {"object_id": "u-ada", "role": "supervisor"}, LAST_MANAGER),
    # only a manager can deactivate someone, and nobody may deactivate themselves (an older rule)
    ("access_deactivate_user", {"object_id": "u-ada"}, "deactivate yourself"),
    ("access_set_user", {"object_id": "u-ada", "capabilities": {"manage_users": "no"}}, LAST_MANAGER),
    ("access_set_matrix_cell", {"role": "admin", "capability": "manage_users", "state": "no"}, LAST_MANAGER),
], ids=["role change", "deactivate", "override", "matrix"])
async def test_a_change_that_leaves_nobody_to_manage_users_is_refused_and_undone(kind, payload, words):
    with pytest.raises(Refused, match=words):
        await _run("u-ada", kind, payload)
    assert await _role_of("u-ada") == ("admin", "active")
    async with async_session() as s:
        record = await records.access_record_for(s, CC, "u-ada")
        assert record.state("manage_users") == "allowed"


@pytest.mark.parametrize("kind, payload", [
    ("access_set_user", {"object_id": "u-ada", "role": "supervisor"}),
    ("access_set_matrix_cell", {"role": "admin", "capability": "manage_users", "state": "with_approval"}),
], ids=["role change", "matrix"])
async def test_the_same_change_passes_while_someone_else_keeps_the_right(kind, payload):
    # Oli, an Ops manager, may create users by the default matrix
    await _add("u-oli", "Oli Ops", "ops_manager")
    await _run("u-ada", kind, payload)
    async with async_session() as s:
        assert await users.count_user_managers(s, CC) >= 1


async def test_only_active_people_with_the_right_allowed_count():
    async with async_session() as s:
        assert await users.count_user_managers(s, CC) == 1  # Ada; Sue's is "with approval"
        await users.invite_user(s, CC, "ivy@cust271.example", actor=SUPER, now=NOW,
                                change=users.UserChange(display_name="Ivy", role_code="admin", all_sites=True))
        await s.commit()
        assert await users.count_user_managers(s, CC) == 1  # an invite cannot act yet
