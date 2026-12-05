"""Chunk 275 (edge step 76, owner's rule of 3 Dec 2026): source first, signal second.

A Teams alert or a channel card is written with its source and held as `awaiting_source`; it is
released only when a mirror write provably contains that very change (its run, its watch event, its
advisory, or the user row at or after the alert's moment). A failed write keeps it held and the
next good write releases it, so nothing rings early and nothing is lost. The in-app bell's waiting
requests come from the same read as the approvals row, and two access mirrors never interleave.
"""
from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import delete, select, text

from app.config.database import async_session
from app.persistence.models.access import AccessApproval, AuditEvent
from app.persistence.models.advisory import Advisory
from app.persistence.models.customer import Customer
from app.persistence.models.notification import (
    CustomerNotificationChannel,
    NotificationDelivery,
    NotificationEvent as EventRow,
)
from app.persistence.models.task import TeamsTask, TeamsTaskRun
from app.persistence.models.teams_binding import TeamsTenantBinding
from app.persistence.models.teams_notification import TeamsNotification
from app.persistence.models.tenant_site import TenantSite
from app.persistence.models.watch import Watch
from app.services.access import edge_mirror
from app.services.access.people import approvals, users
from app.services.advisories import mirror as advisories_mirror
from app.services.notifications import dispatcher
from app.services.notifications.events import NotificationEvent
from app.services.tasks import mirror as tasks_mirror
from app.services.teams import bell, signal_release
from app.services.teams.mirror import InMemoryMirrorWriter
from app.services.watchlist import mirror as watch_mirror
from app.services.watchlist import store as watch_store

from tests.company_fixtures import COMPANY, enabled_company  # noqa: E402

CC = "test_c275"
TENANT = "tenant-275"
SUPER = users.Actor.system("superadmin")


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(microsecond=0)


async def _wipe() -> None:
    async with async_session() as s:
        events = select(EventRow.id).where(EventRow.customer_code == CC)
        await s.execute(delete(NotificationDelivery).where(NotificationDelivery.event_id.in_(events)))
        await s.execute(delete(EventRow).where(EventRow.customer_code == CC))
        for model in (TeamsNotification, AccessApproval, AuditEvent, CustomerNotificationChannel):
            await s.execute(delete(model).where(model.customer_code == CC))
        await s.execute(delete(TeamsTenantBinding).where(TeamsTenantBinding.customer_code == CC))
        await s.execute(delete(Customer).where(Customer.customer_code == CC))
        await s.commit()


@pytest.fixture(autouse=True)
async def _customer():
    await _wipe()
    async with async_session() as s:
        s.add(Customer(customer_code=CC, display_name="C275", timezone="Europe/London"))
        s.add(TenantSite(customer_code=CC, site_id="BRI", name="Brighton", sort_order=1))
        s.add(TeamsTenantBinding(tenant_id=TENANT, customer_code=CC, enabled=True,
                                 email_domains=["cust275.example"]))
        await s.commit()
    yield
    await _wipe()


async def _status(subject_id: str) -> str:
    async with async_session() as s:
        return (await s.execute(select(TeamsNotification.status).where(
            TeamsNotification.customer_code == CC,
            TeamsNotification.subject_id == subject_id))).scalar_one()


async def test_a_routine_alert_waits_for_its_run_to_be_written_and_survives_a_failed_write():
    now = _now()
    async with async_session() as s:
        task = TeamsTask(customer_code=CC, owner_object_id="u-ada", kind="schedule", title="Open picks")
        s.add(task)
        await s.flush()
        run = TeamsTaskRun(id=uuid.uuid4(), task_id=task.id, customer_code=CC, planned_at=now,
                           started_at=now, finished_at=now, trigger="time", outcome="sent", text="42 open")
        s.add(run)
        await bell.queue(s, CC, object_id="u-ada", kind="routine_ran", subject_id=str(run.id),
                         title="Open picks", text="42 open", tab="routines", now=now)
        await s.commit()
        run_id = str(run.id)
    assert await _status(run_id) == "awaiting_source"
    async with async_session() as s:
        with pytest.raises(RuntimeError):
            await tasks_mirror.mirror_user(s, InMemoryMirrorWriter(fail=True), CC, "u-ada", now=now)
    assert await _status(run_id) == "awaiting_source"
    async with async_session() as s:
        await tasks_mirror.mirror_user(s, InMemoryMirrorWriter(), CC, "u-ada", now=now)
    assert await _status(run_id) == "queued"


async def test_a_watch_alert_waits_for_its_event_to_be_written():
    now = _now()
    async with async_session() as s:
        watch = Watch(customer_code=CC, owner_object_id="u-ada", kind="delivery", entity_id="D-123",
                      label="Delivery D-123")
        s.add(watch)
        await s.flush()
        event = await watch_store.record_event(s, watch, old="on_time", new="late", summary="Late",
                                               value=None, is_alert=True, now=now)
        await bell.queue(s, CC, object_id="u-ada", kind="watch_alert", subject_id=str(event.id),
                         title="Delivery D-123", text="Late", tab="watchlist", now=now)
        await s.commit()
        event_id = str(event.id)
    assert await _status(event_id) == "awaiting_source"
    async with async_session() as s:
        await watch_mirror.mirror_user(s, InMemoryMirrorWriter(), CC, "u-ada", now=now)
    assert await _status(event_id) == "queued"


async def _welcome_subject() -> str:
    async with async_session() as s:
        return (await s.execute(select(TeamsNotification.subject_id).where(
            TeamsNotification.customer_code == CC,
            TeamsNotification.kind == "user_welcome"))).scalar_one()


async def test_a_welcome_waits_for_the_persons_access_row():
    async with async_session() as s:
        await users.create_user(s, CC, "u-jo", actor=SUPER, now=_now(),
                                change=users.UserChange(display_name="Jo Example", role_code="picker",
                                                        all_sites=True))
        await s.commit()
    subject = await _welcome_subject()
    assert await _status(subject) == "awaiting_source"
    async with async_session() as s:
        with pytest.raises(RuntimeError):
            await edge_mirror.mirror_customer(s, InMemoryMirrorWriter(fail=True), CC)
        await s.rollback()
    assert await _status(subject) == "awaiting_source"
    async with async_session() as s:
        await edge_mirror.mirror_customer(s, InMemoryMirrorWriter(), CC)
    assert await _status(subject) == "queued"


async def test_a_write_that_read_the_person_before_the_change_does_not_release_the_welcome():
    async with async_session() as s:
        user = await users.create_user(s, CC, "u-jo", actor=SUPER, now=_now(),
                                       change=users.UserChange(display_name="Jo Example",
                                                               role_code="picker", all_sites=True))
        await s.commit()
        user_id, changed_at = user.id, user.updated_at
    subject = await _welcome_subject()
    async with async_session() as s:
        # a mirror that read Jo a second before this change proves nothing about it
        await signal_release.release_welcomes(s, CC, {user_id: changed_at - timedelta(seconds=1)})
        await s.commit()
    assert await _status(subject) == "awaiting_source"
    async with async_session() as s:
        await signal_release.release_welcomes(s, CC, {user_id: changed_at})
        await s.commit()
    assert await _status(subject) == "queued"


async def test_an_advisory_card_waits_until_the_advisory_is_written():
    async with async_session() as s:
        s.add(CustomerNotificationChannel(customer_code=CC, channel_type="teams", name="Ops",
                                          config={}, enabled=True))
        # the advisories row is built inside the enabled company (chunk 287), so the space has
        # one and the advisory names it
        s.add(enabled_company(CC))
        advisory = Advisory(customer_code=CC, agent="stock", severity="high", title="Short pick BRI",
                            dedup_key="k-275", company=COMPANY)
        s.add(advisory)
        await s.commit()
        advisory_id = advisory.id
    await dispatcher.enqueue(NotificationEvent(
        event_type="advisory", customer_code=CC, severity="warning", title="Short pick BRI",
        dedup_key=f"advisory:{advisory_id}", payload={"advisory_id": str(advisory_id)}))

    async def statuses() -> list[str]:
        async with async_session() as s:
            events = select(EventRow.id).where(EventRow.customer_code == CC)
            return list((await s.execute(select(NotificationDelivery.status).where(
                NotificationDelivery.event_id.in_(events)))).scalars())

    assert await statuses() == ["awaiting_source"]
    async with async_session() as s:
        await advisories_mirror.mirror_customer(s, InMemoryMirrorWriter(), CC)
    assert await statuses() == ["pending"]


async def test_a_card_without_a_source_goes_out_as_before():
    async with async_session() as s:
        s.add(CustomerNotificationChannel(customer_code=CC, channel_type="teams", name="Ops",
                                          config={}, enabled=True))
        await s.commit()
    ids = await dispatcher.enqueue(NotificationEvent(
        event_type="channel_test", customer_code=CC, severity="info", title="Test",
        dedup_key=f"test:{uuid.uuid4()}", payload={}))
    assert len(ids) == 1


async def test_the_bell_lists_exactly_the_requests_the_approvals_row_lists():
    async with async_session() as s:
        await users.create_user(s, CC, "u-ada", actor=SUPER, now=_now(), send_welcome=False,
                                change=users.UserChange(display_name="Ada Admin", role_code="admin",
                                                        all_sites=True))
        await approvals.request(s, CC, kind="access_request", requested_by="u-jo",
                                requested_by_name="Jo Example", requested_via="self",
                                title="Access: Jo Example", detail=None, payload={}, now=_now())
        await s.commit()
    mirror = InMemoryMirrorWriter()
    async with async_session() as s:
        await edge_mirror.mirror_customer(s, mirror, CC)
    rows = {env.row_type: env for env in mirror.items.values() if env.pk == f"EYE#{CC}"}
    import json
    pending = {p["reference"] for p in json.loads(rows["approvals"].payload_json)["pending"]}
    bell_items = json.loads(rows["user_inbox"].payload_json)["items"]
    assert {i["id"].split(":", 1)[1] for i in bell_items if i["kind"] == "request_waiting"} == pending


async def test_two_access_mirrors_of_one_customer_never_interleave():
    holder = async_session()
    async with holder as s:
        await s.execute(text("SELECT pg_advisory_xact_lock(hashtext(:k))"),
                        {"k": edge_mirror.lock_key(CC)})
        async with async_session() as other:
            with pytest.raises(asyncio.TimeoutError):
                await asyncio.wait_for(edge_mirror.mirror_customer(other, InMemoryMirrorWriter(), CC),
                                       timeout=1.0)
        await s.rollback()
    async with async_session() as other:
        await asyncio.wait_for(edge_mirror.mirror_customer(other, InMemoryMirrorWriter(), CC), timeout=5.0)
