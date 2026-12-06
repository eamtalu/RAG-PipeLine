"""Chunk 306a: Teams channels have a scope and posters, and web app alerts keep their channels.

The owner, 6 Dec 2026 (Phase 4 Triggers, approved): connecting a Teams channel and choosing it as a
destination are separate tasks. Whoever may manage channels connects one and sets its company, sites
and who may post there. "Gets web app alerts" is one shared setting: the channels that had alerts keep
them, a channel connected from Teams starts without, and Teams may not turn off or remove a channel
the web app uses. Web errors go first and keep half of every channel's budget.

Pinned here
-----------
    routing      a web app event without channels reaches only channels with web app alerts; one that
                 names channels never reaches a channel without them; an app card reaches its channel
    budget       web app alerts are sent first; app cards use at most half a channel's budget
    channel_set  company, sites inside the maker's own, posters, web alerts off for a new one
    guard        Teams cannot turn off or remove a web app channel; a channel in use is not removed;
                 a manager sees what uses a channel
    test mode    channel and group changes are refused in Test
    capability   "Post to Teams channels" exists and no role has it; manage_groups reads "Manage channels"
"""

import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import delete, select

from app.api.v1 import notifications as ops_api
from app.config.database import async_session
from app.persistence.models.access import AuditEvent
from app.persistence.models.customer import Customer
from app.persistence.models.notification import (CustomerNotificationChannel, NotificationChannelPoster,
                                                 NotificationChannelSite)
from app.persistence.models.notification_group import NotificationGroup, NotificationGroupChannel
from app.persistence.models.tenant_company import ENABLED, TenantCompany
from app.persistence.models.tenant_site import TenantSite
from app.services.access.authorization import matrix as matrix_file
from app.services.access.people import users
from app.services.groups import commands, mirror as groups_mirror
from app.services.notifications import dispatcher
from app.services.teams.command_outcome import Refused
from app.services.teams.commands import is_data_action
from app.services.teams.contracts import Command, QuestionJob
from app.services.teams.mirror import InMemoryMirrorWriter

CC = "test_c306a"
NOW = datetime(2026, 12, 6, 12, 0, tzinfo=timezone.utc)
SUPER = users.Actor.system("superadmin")
WEB = uuid.UUID(int=3061)      # made by the web app, gets its alerts
OFF = uuid.UUID(int=3062)      # web app alerts, but switched off
QUIET = uuid.UUID(int=3063)    # connected for triggers, no web app alerts


async def _wipe() -> None:
    async with async_session() as s:
        for model in (AuditEvent, NotificationGroup, CustomerNotificationChannel, TenantCompany):
            await s.execute(delete(model).where(model.customer_code == CC))
        await s.execute(delete(Customer).where(Customer.customer_code == CC))
        await s.commit()


@pytest.fixture(autouse=True)
async def _customer():
    """Brighton and London; an Admin, an Ops manager of every site, a Brighton supervisor; three
    channels: a web app one, a web app one switched off, and a quiet one."""
    await _wipe()
    async with async_session() as s:
        s.add(Customer(customer_code=CC, display_name="C306a", timezone="Europe/London"))
        s.add_all([TenantSite(customer_code=CC, site_id="BRI", name="Brighton", sort_order=1),
                   TenantSite(customer_code=CC, site_id="LON", name="London", sort_order=2)])
        s.add(TenantCompany(customer_code=CC, company="915", state=ENABLED, first_seen_at=NOW, last_seen_at=NOW))
        s.add_all([CustomerNotificationChannel(id=WEB, customer_code=CC, channel_type="teams", name="support",
                                               config={}),
                   CustomerNotificationChannel(id=OFF, customer_code=CC, channel_type="teams", name="old",
                                               config={}, enabled=False),
                   CustomerNotificationChannel(id=QUIET, customer_code=CC, channel_type="teams", name="night",
                                               config={}, gets_web_alerts=False, created_by="u-ops")])
        await s.commit()
        for oid, name, role, sites in (("u-adm", "Ada Admin", "admin", ()),
                                       ("u-ops", "Olu Ops", "ops_manager", ()),
                                       ("u-sam", "Sam Super", "supervisor", ("BRI",))):
            await users.create_user(s, CC, oid, actor=SUPER, now=NOW, change=users.UserChange(
                display_name=name, role_code=role, site_ids=sites or None, all_sites=not sites))
        await s.commit()
    yield
    await _wipe()


def _job(sender: str, kind: str, payload: dict) -> QuestionJob:
    return QuestionJob(job_id=f"j-{uuid.uuid4()}", tenant_id="t", customer_code=CC, conversation_id="c",
                       sender_object_id=sender, sender_name=sender, question=f"channels: {kind}", source="tab",
                       site_id="BRI", command=Command(kind=kind, by=sender, payload=payload))


async def _run(sender: str, kind: str, payload: dict):
    return await commands.run(_job(sender, kind, payload), mirror=InMemoryMirrorWriter(), now=NOW)


async def _channel(name: str) -> CustomerNotificationChannel:
    async with async_session() as db:
        return await db.scalar(select(CustomerNotificationChannel).where(
            CustomerNotificationChannel.customer_code == CC, CustomerNotificationChannel.name == name))


async def _resolved(event_type: str, targets: list[uuid.UUID] | None) -> list[str]:
    event = SimpleNamespace(customer_code=CC, event_type=event_type,
                            target_channel_ids=[str(t) for t in targets] if targets else None)
    async with async_session() as db:
        return sorted(c.name for c in await dispatcher._resolve_channels(db, event))


# ==================================================== 1. web app routing


async def test_a_web_app_alert_without_channels_reaches_only_the_enabled_channels_with_web_alerts():
    for event_type in ("transaction_error", "digest", "rollup", "manual"):
        assert await _resolved(event_type, None) == ["support"], event_type


async def test_a_web_app_alert_that_names_a_quiet_channel_still_never_reaches_it():
    assert await _resolved("manual", [WEB, QUIET]) == ["support"]


async def test_an_app_card_reaches_the_channel_it_names_with_or_without_web_alerts():
    for event_type in ("advisory", "advisory_cap", "advisory_summary", "schedule"):
        assert await _resolved(event_type, [QUIET]) == ["night"], event_type
        assert await _resolved(event_type, [WEB]) == ["support"], event_type


async def test_a_channel_made_by_the_web_app_gets_its_alerts_and_the_ops_api_shows_it_read_only():
    row = await _channel("support")
    shown = ops_api._ser_channel(row)
    assert shown["gets_web_alerts"] is True and shown["company"] is None
    assert "gets_web_alerts" not in ops_api.UpdateChannelRequest.model_fields


# ==================================================== 2. web errors first, app cards half the budget


def _due(channel: uuid.UUID, event_type: str, n: int) -> list:
    return [(SimpleNamespace(id=uuid.uuid4(), channel_id=channel, next_attempt_at=None, event_type=event_type),
             CC) for _ in range(n)]


def test_web_app_alerts_are_sent_first_and_app_cards_use_at_most_half_the_budget():
    selected = _due(WEB, "advisory", 6) + _due(WEB, "transaction_error", 2)
    budgets = {WEB: dispatcher.Budget(total=4, app=2)}
    claimed = dispatcher._spend_budgets(dispatcher.web_first(selected), budgets, now=NOW,
                                        lease=timedelta(minutes=1))
    kinds = [row.event_type for row, _cc in selected if row.id in claimed]
    assert sorted(kinds) == ["advisory", "advisory", "transaction_error", "transaction_error"]


def test_when_app_cards_spent_their_half_web_alerts_still_get_the_rest():
    selected = _due(WEB, "advisory", 3) + _due(WEB, "transaction_error", 3)
    budgets = {WEB: dispatcher.Budget(total=4, app=0)}
    claimed = dispatcher._spend_budgets(dispatcher.web_first(selected), budgets, now=NOW,
                                        lease=timedelta(minutes=1))
    kinds = [row.event_type for row, _cc in selected if row.id in claimed]
    assert kinds == ["transaction_error"] * 3
    # nothing is dropped: the held cards are rescheduled, not failed
    assert all(row.next_attempt_at is not None for row, _cc in selected)


def test_the_app_share_is_half_the_channel_limit_rounded_down():
    assert dispatcher.Budget.of(limit=20, sent=5, app_sent=4) == dispatcher.Budget(total=15, app=6)
    assert dispatcher.Budget.of(limit=3, sent=0, app_sent=1) == dispatcher.Budget(total=3, app=0)


# ==================================================== 3. connecting a channel in one step


async def test_a_manager_connects_a_channel_with_its_company_sites_and_posters_and_no_web_alerts():
    await _run("u-ops", "channel_set", {
        "name": "stock", "webhook_url": "https://x.test/hook", "company": "915", "all_sites": False,
        "site_ids": ["BRI", "LON"], "posters": [{"kind": "role", "value": "supervisor"},
                                                {"kind": "person", "value": "u-sam"}]})
    row = await _channel("stock")
    assert (row.company, row.all_sites, row.gets_web_alerts, row.enabled) == ("915", False, False, True)
    async with async_session() as db:
        sites = sorted((await db.execute(select(NotificationChannelSite.site_id).where(
            NotificationChannelSite.channel_id == row.id))).scalars())
        posters = sorted((await db.execute(select(NotificationChannelPoster.kind, NotificationChannelPoster.value)
                                           .where(NotificationChannelPoster.channel_id == row.id))).all())
    assert sites == ["BRI", "LON"]
    assert posters == [("person", "u-sam"), ("role", "supervisor")]


async def test_a_channel_cannot_reach_sites_its_maker_cannot_see_or_name_an_unknown_poster():
    async with async_session() as db:
        from app.services.access.authorization import records
        await records.set_matrix_cell(db, CC, "supervisor", "manage_groups", "allowed",
                                      actor=SUPER)
        await db.commit()
    with pytest.raises(Refused, match="London|every site"):
        await _run("u-sam", "channel_set", {"name": "x", "webhook_url": "https://x.test/h", "site_ids": ["LON"]})
    for poster in ({"kind": "role", "value": "astronaut"}, {"kind": "person", "value": "u-nobody"},
                   {"kind": "team", "value": "x"}):
        with pytest.raises(Refused):
            await _run("u-ops", "channel_set", {"name": "y", "webhook_url": "https://x.test/h", "posters": [poster]})


async def test_only_teams_turns_web_alerts_on_or_off_for_a_channel():
    await _run("u-ops", "channel_set", {"channel_id": str(QUIET), "name": "night", "gets_web_alerts": True})
    assert (await _channel("night")).gets_web_alerts is True


# ==================================================== 4. guards and dependencies


async def test_teams_cannot_turn_off_or_remove_a_channel_the_web_app_uses():
    with pytest.raises(Refused, match="web app"):
        await _run("u-adm", "channel_set", {"channel_id": str(WEB), "name": "support", "enabled": False})
    with pytest.raises(Refused, match="web app"):
        await _run("u-adm", "channel_delete", {"channel_id": str(WEB)})
    # its trigger access may still be managed from Teams
    await _run("u-adm", "channel_set", {"channel_id": str(WEB), "name": "support", "company": "915",
                                        "posters": [{"kind": "role", "value": "supervisor"}]})
    row = await _channel("support")
    assert row.enabled is True and row.company == "915"


async def test_a_channel_still_in_use_is_not_removed_and_its_manager_sees_what_uses_it():
    async with async_session() as db:
        group = NotificationGroup(customer_code=CC, name="Stock alerts", topics=["advisory:stock"],
                                  min_severity="high", all_sites=True, created_by="u-ops")
        db.add(group)
        await db.flush()
        db.add(NotificationGroupChannel(group_id=group.id, channel_id=QUIET))
        await db.commit()
    with pytest.raises(Refused, match="Stock alerts"):
        await _run("u-ops", "channel_delete", {"channel_id": str(QUIET)})
    async with async_session() as db:
        payload = await groups_mirror.groups_payload(db, CC, now=NOW)
    by_name = {c["name"]: c for c in payload["channels"]}
    assert by_name["night"]["used_by"] == ["Legacy group Stock alerts"]
    assert by_name["support"]["used_by"] == ["Web app alerts"]
    # a channel with no company and no sites is not scoped yet, so nothing may choose it
    assert by_name["night"]["scope_label"] is None and by_name["night"]["company"] is None


async def test_turning_off_a_quiet_channel_is_allowed_for_its_manager():
    await _run("u-ops", "channel_set", {"channel_id": str(QUIET), "name": "night", "enabled": False})
    assert (await _channel("night")).enabled is False


# ==================================================== 5. Test mode and the capability


def test_channel_and_group_changes_are_refused_in_test():
    for kind in ("channel_set", "channel_delete", "channel_test", "group_set", "group_delete"):
        assert is_data_action(kind), kind


def test_post_to_teams_channels_exists_and_no_role_has_it():
    m = matrix_file.load()
    assert "post_to_teams_channels" in m.capability_codes
    assert [r for r in m.role_codes if m.default(r, "post_to_teams_channels") == "allowed"] == []
    names = {c.code: c.name for c in m.capabilities}
    assert names["manage_groups"] == "Manage channels"
    assert names["post_to_teams_channels"] == "Post to Teams channels"
