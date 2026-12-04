"""Chunk 277: a matrix cell is Allowed or No; "with approval" is removed (owner, 4 Dec 2026).

Only "Create & edit users" ever acted on "with approval" (an invite became a request); everywhere
else it already behaved as No. The owner chose two states, with every existing "with approval"
cell or per-person override turned into No, one audit line each, so the Audit tab says why.
"""

from datetime import datetime, timezone

import pytest
from sqlalchemy import delete, select

from app.config.database import async_session, engine
from app.persistence.models.access import AccessRoleCapability, AuditEvent, TeamsUserCapability
from app.persistence.models.customer import Customer
from app.persistence.models.tenant_site import TenantSite
from app.services.access import admin_commands, audit
from app.services.access.authorization import records, two_state
from app.services.access.authorization.matrix import ALLOWED, NO, WITH_APPROVAL, load
from app.services.access.people import users
from app.services.teams.command_outcome import Refused

CC = "test_c277"
OTHER = "test_c277_other"
NOW = datetime(2026, 12, 4, 13, 0, tzinfo=timezone.utc)
SUPER = users.Actor.system("superadmin")


async def _wipe() -> None:
    async with async_session() as s:
        await s.execute(delete(Customer).where(Customer.customer_code.in_([CC, OTHER])))
        await s.commit()


@pytest.fixture(autouse=True)
async def _customers():
    await _wipe()
    async with async_session() as s:
        for code in (CC, OTHER):
            s.add(Customer(customer_code=code, display_name=code))
            s.add(TenantSite(customer_code=code, site_id="BRI", name="Brighton", sort_order=1))
        await s.commit()
    yield
    await _wipe()


async def _cell(db, code: str, role: str, capability: str) -> str:
    return (await db.execute(select(AccessRoleCapability.state).where(
        AccessRoleCapability.customer_code == code, AccessRoleCapability.role_code == role,
        AccessRoleCapability.capability_code == capability))).scalar_one()


async def _plant_with_approval(db, code: str, cells: list[tuple[str, str]]) -> None:
    # the state before this chunk: cells an Admin set to "with approval"
    await records.ensure_matrix(db, code)
    for role, capability in cells:
        row = (await db.execute(select(AccessRoleCapability).where(
            AccessRoleCapability.customer_code == code, AccessRoleCapability.role_code == role,
            AccessRoleCapability.capability_code == capability))).scalar_one()
        row.state = WITH_APPROVAL


def test_the_seeded_matrix_has_no_with_approval():
    m = load()
    assert WITH_APPROVAL not in {m.default(r.code, c.code) for r in m.roles for c in m.capabilities}
    # the cells that were "with approval" in the file start as No
    assert m.default("supervisor", "view_all_sites") == NO and m.default("picker", "ask") == NO
    assert m.default("supervisor", "manage_users") == NO and m.default("ops_manager", "manage_users") == ALLOWED


async def test_setting_a_cell_to_with_approval_is_refused_and_allowed_and_no_still_work():
    async with async_session() as db:
        await records.ensure_matrix(db, CC)
        with pytest.raises(ValueError, match="a cell is Allowed or No"):
            await records.set_matrix_cell(db, CC, "supervisor", "export", WITH_APPROVAL, actor=SUPER)
        await records.set_matrix_cell(db, CC, "supervisor", "export", ALLOWED, actor=SUPER)
        await records.set_matrix_cell(db, CC, "supervisor", "export", NO, actor=SUPER)
        await db.commit()
        assert await _cell(db, CC, "supervisor", "export") == NO


async def test_the_admin_command_refuses_with_approval_in_words():
    job = admin_commands_job("access_set_matrix_cell",
                             {"role": "supervisor", "capability": "export", "state": WITH_APPROVAL})
    async with async_session() as db:
        await records.ensure_matrix(db, CC)
        admin = records.AccessRecord(CC, "u-admin", "Ada Admin", "admin", "Admin", "active", True, (),
                                     {"manage_users": ALLOWED})
        with pytest.raises(Refused, match="a cell is Allowed or No"):
            await admin_commands._set_matrix_cell(db, job, admin, SUPER, job.command.payload, NOW)


def admin_commands_job(kind: str, payload: dict):
    from app.services.teams.contracts import Command, QuestionJob
    return QuestionJob(job_id="j-277", tenant_id="t", customer_code=CC, conversation_id="c",
                       sender_object_id="u-admin", sender_name="Ada Admin", question="set a cell",
                       command=Command(kind=kind, payload=payload))


async def test_two_saves_of_the_same_cell_in_a_row_end_with_the_last_each_audited():
    async with async_session() as db:
        await records.ensure_matrix(db, CC)
        await records.set_matrix_cell(db, CC, "picker", "export", ALLOWED, actor=SUPER)
        await records.set_matrix_cell(db, CC, "picker", "export", NO, actor=SUPER)
        await db.commit()
        assert await _cell(db, CC, "picker", "export") == NO
        texts = [e.text for e in await audit.recent_events(db, CC) if e.action == "access.matrix_changed"]
    assert texts[:2] == ["superadmin set export for picker: allowed → no",
                         "superadmin set export for picker: no → allowed"]


async def test_retiring_with_approval_turns_every_such_cell_and_override_into_no_with_one_audit_line_each():
    # Step 1: The live picture of 4 Dec: six cells on one customer, one on another, and a
    # per-person override; allowed and no cells must not move
    async with async_session() as db:
        await _plant_with_approval(db, CC, [
            ("shift_lead", "manage_users"), ("shift_lead", "run_actions"), ("supervisor", "approve"),
            ("supervisor", "export"), ("supervisor", "manage_users"), ("supervisor", "view_all_sites")])
        await _plant_with_approval(db, OTHER, [("picker", "ask")])
        person = await users.create_user(db, CC, "u-sam", actor=SUPER, now=NOW, change=users.UserChange(
            display_name="Sam Super", role_code="supervisor", site_ids=("BRI",)))
        db.add(TeamsUserCapability(user_id=person.id, capability_code="export", state=WITH_APPROVAL))
        await db.commit()
        allowed_before = await _cell(db, CC, "ops_manager", "manage_users")

    # Step 2: The one-off move, as the migration runs it (a sync connection)
    async with engine.begin() as conn:
        moved = await conn.run_sync(two_state.retire_with_approval, NOW)
    assert moved == {"cells": 7, "overrides": 1}

    async with async_session() as db:
        left = (await db.execute(select(AccessRoleCapability).where(
            AccessRoleCapability.customer_code.in_([CC, OTHER]),
            AccessRoleCapability.state == WITH_APPROVAL))).scalars().all()
        assert left == []
        assert await _cell(db, CC, "supervisor", "manage_users") == NO
        assert await _cell(db, CC, "ops_manager", "manage_users") == allowed_before == ALLOWED
        override = (await db.execute(select(TeamsUserCapability.state).where(
            TeamsUserCapability.user_id == person.id))).scalar_one()
        assert override == NO
        events = [e for e in (await db.execute(select(AuditEvent).where(
            AuditEvent.customer_code.in_([CC, OTHER])))).scalars().all()
            if (e.detail or {}).get("reason") == two_state.REASON]
    assert len(events) == 8
    cell_texts = sorted(e.text for e in events if e.action == "access.matrix_changed")
    assert "System set manage_users for supervisor: with_approval → no (With approval was removed)" in cell_texts
    assert all(e.detail == {"before": WITH_APPROVAL, "after": NO, "reason": "with_approval_removed"}
               for e in events)
    person_lines = [e for e in events if e.subject_kind == "user"]
    assert [(e.subject_id, e.capability_code) for e in person_lines] == [("u-sam", "export")]

    # Step 3: Running it again moves nothing and writes nothing
    async with engine.begin() as conn:
        assert await conn.run_sync(two_state.retire_with_approval, NOW) == {"cells": 0, "overrides": 0}


async def test_a_stray_with_approval_is_read_as_a_refusal_and_never_as_a_request():
    record = records.AccessRecord(CC, "u-1", "Sam", "supervisor", "Supervisor", "active", False, ("BRI",),
                                  {"manage_users": WITH_APPROVAL, "view_all_sites": WITH_APPROVAL})
    for capability in ("manage_users", "view_all_sites"):
        decision = records.decide(record, capability, None)
        assert decision.outcome == "refused" and "not allowed" in decision.reason


async def test_a_person_override_of_with_approval_is_refused():
    async with async_session() as db:
        await records.ensure_matrix(db, CC)
        with pytest.raises(ValueError, match="export is Allowed or No"):
            await users.create_user(db, CC, "u-kim", actor=SUPER, now=NOW, change=users.UserChange(
                display_name="Kim", role_code="supervisor", site_ids=("BRI",),
                capabilities={"export": WITH_APPROVAL}))
