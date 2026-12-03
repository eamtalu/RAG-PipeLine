"""Chunk 274 (edge step 75, owner's decisions of 3 Dec 2026): an Admin deletes a deactivated person
completely. Their user row, routines, watches, group places, settings and Ask history go; an
advisory assigned to them goes back to unassigned; their open requests are withdrawn; every
earlier audit line stays and one more says who deleted them. Only "Create & edit users" allowed
outright may delete, only someone already deactivated (or an invite withdrawn or expired), and
never oneself.
"""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import delete, func, select

from app.config.database import async_session
from app.persistence.models.access import AccessApproval, AuditEvent, TeamsUser
from app.persistence.models.advisory import Advisory
from app.persistence.models.customer import Customer
from app.persistence.models.notification_group import NotificationGroup, NotificationGroupMember
from app.persistence.models.preference import Preference
from app.persistence.models.quota_window import QuotaWindow
from app.persistence.models.task import TeamsTask, TeamsTaskProposal
from app.persistence.models.teams_binding import TeamsTenantBinding
from app.persistence.models.teams_conversation import TeamsConversation
from app.persistence.models.teams_conversation_turn import TeamsConversationTurn
from app.persistence.models.teams_notification import TeamsNotification
from app.persistence.models.tenant_site import TenantSite
from app.persistence.models.watch import Watch, WatchNotNow
from app.services.access import admin_commands
from app.services.access.people import approvals, users
from app.services.teams.command_outcome import Refused
from app.services.teams.contracts import Command, QuestionJob
from app.services.teams.mirror import InMemoryMirrorWriter, envelope

CC = "test_c274"
TENANT = "tenant-274"
NOW = datetime(2026, 12, 3, 16, 0, tzinfo=timezone.utc)
SUPER = users.Actor.system("superadmin")
#: the tables without a customer foreign key, wiped by hand
LOOSE = (TeamsConversationTurn, TeamsConversation, QuotaWindow)


async def _wipe() -> None:
    async with async_session() as s:
        for model in (TeamsNotification, AccessApproval, AuditEvent, *LOOSE):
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


async def _give_things(oid: str) -> uuid.UUID:
    """A routine, a watch, a group place, a setting, Ask history, a quota and an advisory."""
    async with async_session() as s:
        s.add(TeamsTask(customer_code=CC, owner_object_id=oid, kind="reminder", title=f"r-{oid}"))
        s.add(Watch(customer_code=CC, owner_object_id=oid, kind="delivery", entity_id=f"D-{oid}",
                    label=f"w-{oid}"))
        s.add(WatchNotNow(customer_code=CC, owner_object_id=oid, kind="delivery", entity_id="D-1",
                          until=NOW + timedelta(days=1)))
        group = NotificationGroup(customer_code=CC, name=f"g-{oid}", created_by="u-ada")
        s.add(group)
        await s.flush()
        s.add(NotificationGroupMember(group_id=group.id, object_id=oid))
        s.add(Preference(customer_code=CC, subject_kind="user", subject_id=oid, area="display",
                         settings={"density": "compact"}))
        s.add(TeamsConversation(customer_code=CC, conversation_id=f"c-{oid}", sender_object_id=oid,
                                title="Late deliveries", started_at=NOW, last_turn_at=NOW))
        s.add(TeamsConversationTurn(customer_code=CC, conversation_id=f"c-{oid}", role="user",
                                    content="Late deliveries?", sender_object_id=oid,
                                    job_id=f"job-{oid}"))
        s.add(QuotaWindow(customer_code=CC, user_id=oid, window_start=NOW, used=3))
        advisory = Advisory(customer_code=CC, agent="stock", severity="high", title=f"a-{oid}",
                            dedup_key=f"k-{oid}", assignee_object_id=oid)
        s.add(advisory)
        await s.flush()
        await s.commit()
        return advisory.id


@pytest.fixture(autouse=True)
async def _customer():
    # Ada and Amy are Admins, Sue is a Supervisor ("with approval"), Steve is the one deleted
    await _wipe()
    async with async_session() as s:
        s.add(Customer(customer_code=CC, display_name="C274", timezone="Europe/London"))
        s.add(TenantSite(customer_code=CC, site_id="BRI", name="Brighton", sort_order=1))
        s.add(TeamsTenantBinding(tenant_id=TENANT, customer_code=CC, enabled=True,
                                 email_domains=["cust274.example"]))
        await s.commit()
    await _add("u-ada", "Ada Admin", "admin")
    await _add("u-amy", "Amy Admin", "admin")
    await _add("u-sue", "Sue Super", "supervisor")
    await _add("u-steve", "Steve Example", "picker")
    yield
    await _wipe()


def _job(sender: str, kind: str, payload: dict) -> QuestionJob:
    return QuestionJob(job_id=f"j-{uuid.uuid4()}", tenant_id=TENANT, customer_code=CC,
                       conversation_id="c", sender_object_id=sender, sender_name=sender,
                       question=f"admin: {kind}", source="tab",
                       command=Command(kind=kind, by=sender, payload=payload))


async def _run(sender: str, kind: str, payload: dict, mirror: InMemoryMirrorWriter | None = None):
    return await admin_commands.run(_job(sender, kind, payload),
                                    mirror=mirror or InMemoryMirrorWriter(), now=NOW)


async def _count(model, *where) -> int:
    async with async_session() as s:
        return (await s.execute(select(func.count()).select_from(model).where(*where))).scalar_one()


async def _deactivate(oid: str) -> None:
    await _run("u-ada", "access_deactivate_user", {"object_id": oid})


async def test_a_deactivated_person_is_deleted_with_everything_that_is_theirs():
    advisory_id = await _give_things("u-steve")
    await _give_things("u-amy")
    await _deactivate("u-steve")
    outcome = await _run("u-ada", "access_delete_user", {"object_id": "u-steve"})
    assert outcome.text == "deleted Steve Example"
    steve = "u-steve"
    assert await _count(TeamsUser, TeamsUser.customer_code == CC, TeamsUser.object_id == steve) == 0
    for model, column in ((TeamsTask, TeamsTask.owner_object_id), (Watch, Watch.owner_object_id),
                          (WatchNotNow, WatchNotNow.owner_object_id),
                          (NotificationGroupMember, NotificationGroupMember.object_id),
                          (Preference, Preference.subject_id),
                          (TeamsConversation, TeamsConversation.sender_object_id),
                          (TeamsConversationTurn, TeamsConversationTurn.sender_object_id),
                          (QuotaWindow, QuotaWindow.user_id)):
        assert await _count(model, column == steve) == 0, model.__tablename__
        # Amy's own things are untouched
        assert await _count(model, column == "u-amy") == 1, model.__tablename__
    async with async_session() as s:
        advisory = await s.get(Advisory, advisory_id)
        assert advisory is not None and advisory.assignee_object_id is None
        # the group Steve was in stays for its other members
        assert (await s.execute(select(func.count()).select_from(NotificationGroup)
                                .where(NotificationGroup.customer_code == CC))).scalar_one() == 2


async def test_earlier_audit_lines_stay_and_one_more_says_who_deleted_them():
    await _deactivate("u-steve")
    before = await _count(AuditEvent, AuditEvent.customer_code == CC,
                          AuditEvent.subject_id == "u-steve")
    await _run("u-ada", "access_delete_user", {"object_id": "u-steve"})
    async with async_session() as s:
        rows = (await s.execute(select(AuditEvent).where(
            AuditEvent.customer_code == CC, AuditEvent.subject_id == "u-steve")
            .order_by(AuditEvent.at, AuditEvent.id))).scalars().all()
    assert len(rows) == before + 1
    deleted = [r for r in rows if r.action == "access.user_deleted"]
    assert len(deleted) == 1 and deleted[0].text == "u-ada deleted Steve Example"
    assert deleted[0].actor_object_id == "u-ada"


async def test_their_open_requests_are_withdrawn_so_nobody_decides_for_a_deleted_person():
    async with async_session() as s:
        row = await approvals.request(db=s, customer_code=CC, kind="access_request",
                                      requested_by="u-steve", requested_by_name="Steve Example",
                                      requested_via="admin", title="More sites", detail=None,
                                      payload={}, now=NOW)
        reference = row.reference
        await s.commit()
    await _deactivate("u-steve")
    await _run("u-ada", "access_delete_user", {"object_id": "u-steve"})
    async with async_session() as s:
        row = (await s.execute(select(AccessApproval).where(
            AccessApproval.customer_code == CC, AccessApproval.reference == reference))).scalar_one()
    assert row.status == "withdrawn"


async def test_their_rows_leave_the_edge_table():
    mirror = InMemoryMirrorWriter()
    for row_type in ("user_tasks", "user_task_runs", "user_groups", "user_watches", "user_prefs",
                     "user_inbox", "user_history", "user_access", "access_request"):
        await mirror.put(envelope(row_type, CC, payload={}, as_of="x", now=0, user_id="u-steve"))
    await mirror.put(envelope("history_turn", CC, payload={}, as_of="x", now=0,
                              user_id="u-steve", job_id="job-u-steve"))
    await mirror.put(envelope("user_tasks", CC, payload={}, as_of="x", now=0, user_id="u-amy"))
    await _give_things("u-steve")
    await _deactivate("u-steve")
    await _run("u-ada", "access_delete_user", {"object_id": "u-steve"}, mirror=mirror)
    keys = [sk for (_, sk) in mirror.items]
    assert [sk for sk in keys if sk.startswith("USER#u-steve#")] == []
    # a colleague's rows stay
    assert "USER#u-amy#TASKS" in keys


async def test_an_active_person_must_be_deactivated_first():
    with pytest.raises(Refused, match="Deactivate"):
        await _run("u-ada", "access_delete_user", {"object_id": "u-steve"})
    assert await _count(TeamsUser, TeamsUser.object_id == "u-steve") == 1


async def test_nobody_deletes_themselves():
    with pytest.raises(Refused, match="yourself"):
        await _run("u-ada", "access_delete_user", {"object_id": "u-ada"})


async def test_with_approval_is_not_enough_to_delete():
    await _deactivate("u-steve")
    with pytest.raises(Refused):
        await _run("u-sue", "access_delete_user", {"object_id": "u-steve"})
    assert await _count(TeamsUser, TeamsUser.object_id == "u-steve") == 1
    assert await _count(AccessApproval, AccessApproval.customer_code == CC) == 0


async def test_a_withdrawn_invite_is_deleted_by_email():
    async with async_session() as s:
        await users.invite_user(s, CC, "jo@cust274.example", actor=SUPER, now=NOW,
                                change=users.UserChange(display_name="Jo Example",
                                                        role_code="picker", all_sites=True))
        await s.commit()
    await _run("u-ada", "access_deactivate_user", {"email": "jo@cust274.example"})
    outcome = await _run("u-ada", "access_delete_user", {"email": "jo@cust274.example"})
    assert outcome.text == "deleted Jo Example"
    assert await _count(TeamsUser, TeamsUser.customer_code == CC,
                        TeamsUser.email == "jo@cust274.example") == 0


async def test_an_open_invite_must_be_withdrawn_first():
    async with async_session() as s:
        await users.invite_user(s, CC, "jo@cust274.example", actor=SUPER, now=NOW,
                                change=users.UserChange(display_name="Jo Example",
                                                        role_code="picker", all_sites=True))
        await s.commit()
    with pytest.raises(Refused, match="Withdraw"):
        await _run("u-ada", "access_delete_user", {"email": "jo@cust274.example"})


async def test_an_expired_invite_is_deleted_without_withdrawing():
    async with async_session() as s:
        await users.invite_user(s, CC, "old@cust274.example", actor=SUPER,
                                now=NOW - timedelta(days=60),
                                change=users.UserChange(display_name="Old Invite",
                                                        role_code="picker", all_sites=True))
        await s.commit()
    outcome = await _run("u-ada", "access_delete_user", {"email": "old@cust274.example"})
    assert outcome.text == "deleted Old Invite"


async def test_the_sweep_removes_a_deleted_persons_rows_again_for_a_day():
    from app.services.access import audit, edge_mirror

    mirror = InMemoryMirrorWriter()
    for oid in ("u-gone", "u-long-gone"):
        await mirror.put(envelope("user_inbox", CC, payload={}, as_of="x", now=0, user_id=oid))
    async with async_session() as s:
        for oid, hours in (("u-gone", 2), ("u-long-gone", 30)):
            await audit.record_event(s, CC, actor_object_id="u-ada", action="access.user_deleted",
                                     decision="allowed", text="u-ada deleted someone",
                                     subject_kind="user", subject_id=oid,
                                     at=NOW - timedelta(hours=hours))
        await s.commit()
        await edge_mirror.mirror_customer(s, mirror, CC, now=NOW)
    keys = [sk for (_, sk) in mirror.items]
    assert "USER#u-gone#INBOX" not in keys
    # older than a day: the sweep has stopped retrying
    assert "USER#u-long-gone#INBOX" in keys


async def test_someone_added_back_after_deletion_keeps_their_new_rows():
    from app.services.access import audit, edge_mirror

    mirror = InMemoryMirrorWriter()
    async with async_session() as s:
        # Sue was deleted an hour ago and has been added again since
        await audit.record_event(s, CC, actor_object_id="u-ada", action="access.user_deleted",
                                 decision="allowed", text="u-ada deleted Sue Super",
                                 subject_kind="user", subject_id="u-sue",
                                 at=NOW - timedelta(hours=1))
        await s.commit()
        await edge_mirror.mirror_customer(s, mirror, CC, now=NOW)
    assert "USER#u-sue#ACCESS" in [sk for (_, sk) in mirror.items]
