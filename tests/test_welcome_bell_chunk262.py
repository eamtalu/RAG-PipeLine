"""The welcome bell and the install link (chunks 262 to 268).

A bell reaches only a person who has eSmart Eye ("The Teams app must be installed for the
recipient"). Since chunk 268 (owner's decision of 1 Dec 2026) nobody installs the app for anyone:
people add it themselves from an install link, sent by the developer (first admin, by email) or by
an admin (Teams chat, or a copied message). So an invite rings no bell; a person who already has
the app is told by bell when they are created, approved, activated or restored. People shows what
became of each bell, and "App removed" for someone Microsoft says no longer has the app.

Pinned here
-----------
    no bell        an invite (the invitee has no app yet), a role or site edit, a user created as
                   pending approval, --no-welcome
    bell           a new active user and an activation ("You're invited"), a restore; delivered
                   as a plain bell, never an install; no quiet hours wait
    shown          People lists the newest welcome of each person, and "App removed"
    sent again     a refused or failed welcome, as the same row; never to a pending invite
    install link   the link and the invite text; recording that it was sent remembers the moment
                   on a signed-in person, so their next open shows the pin screen again
    directory      a person whose directory is not learned yet is reached through their email
"""
from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import delete, select

from app.config.database import async_session
from app.persistence.models.customer import Customer
from app.persistence.models.teams_binding import TeamsTenantBinding
from app.persistence.models.teams_notification import TeamsNotification
from app.persistence.models.tenant_site import TenantSite
from app.services.access import admin_commands, audit
from app.services.access.authorization import records as access_records
from app.services.access.people import invite_link, users, welcome
from app.services.preferences import areas
from app.services.teams import bell
from app.services.teams.command_outcome import Refused
from app.services.teams.contracts import Command, QuestionJob
from app.services.teams.mirror import InMemoryMirrorWriter

CC = "test_c262"
TENANT = "tenant-262"
NOW = datetime(2026, 11, 30, 10, 0, tzinfo=timezone.utc)
SUPER = users.Actor.system("superadmin")
JO = "jo@cust262.example"
NOT_INSTALLED = ("NotFound: Failed to find Teams application 'app-1' within the recipient's "
                 "installed applications")


async def _wipe() -> None:
    async with async_session() as s:
        await s.execute(delete(TeamsNotification).where(TeamsNotification.customer_code == CC))
        await s.execute(delete(TeamsTenantBinding).where(TeamsTenantBinding.customer_code == CC))
        await s.execute(delete(Customer).where(Customer.customer_code == CC))
        await s.commit()


@pytest.fixture(autouse=True)
async def _customer():
    await _wipe()
    async with async_session() as s:
        s.add(Customer(customer_code=CC, display_name="C262", timezone="Europe/London"))
        s.add(TenantSite(customer_code=CC, site_id="BRI", name="Brighton", sort_order=1))
        s.add(TeamsTenantBinding(tenant_id=TENANT, customer_code=CC, enabled=True,
                                 email_domains=["cust262.example"]))
        await s.commit()
    yield
    await _wipe()


def _change(**kw) -> users.UserChange:
    return users.UserChange(**{"display_name": "Jo Bloggs", "role_code": "supervisor",
                               "site_ids": ("BRI",), **kw})


async def _welcomes() -> list[TeamsNotification]:
    async with async_session() as s:
        return list((await s.execute(select(TeamsNotification).where(
            TeamsNotification.customer_code == CC).order_by(TeamsNotification.created_at))).scalars())


class _Poster:
    def __init__(self, *answers: bell.Handed):
        self.answers, self.payloads = list(answers), []

    async def post(self, payload: dict) -> bell.Handed:
        self.payloads.append(payload)
        return self.answers.pop(0) if self.answers else bell.Handed("sent")


async def _deliver(poster, now=NOW) -> dict:
    return await bell.deliver_pending(poster, now=now, only=[CC])


async def _person(object_id: str = "u-sam", name: str = "Sam Super", **kw) -> None:
    async with async_session() as s:
        await users.create_user(s, CC, object_id, actor=SUPER, now=NOW, send_welcome=False,
                                change=_change(display_name=name, **kw))
        await s.commit()


async def _admin() -> None:
    async with async_session() as s:
        await users.create_user(s, CC, "u-ada", actor=SUPER, now=NOW, send_welcome=False,
                                change=users.UserChange(display_name="Ada Admin", role_code="admin",
                                                        all_sites=True))
        await s.commit()


async def _routine_bell(object_id: str, status: str, error: str | None, at) -> None:
    async with async_session() as s:
        s.add(TeamsNotification(id=uuid.uuid4(), customer_code=CC, object_id=object_id,
                                kind="routine_ran", subject_id=str(uuid.uuid4()), title="Open picks",
                                text="", tab="routines", status=status, error=error, attempts=0,
                                created_at=at))
        await s.commit()


def _job(sender: str, kind: str, payload: dict) -> QuestionJob:
    return QuestionJob(job_id=f"j-{uuid.uuid4()}", tenant_id=TENANT, customer_code=CC,
                       conversation_id="c", sender_object_id=sender, sender_name="Ada Admin",
                       question=f"admin: {kind}", source="tab",
                       command=Command(kind=kind, by="Ada", payload=payload))


# ==================================================== 1. which changes ring a bell


async def test_an_invite_rings_no_bell_because_the_invitee_has_no_app_yet():
    async with async_session() as s:
        await users.invite_user(s, CC, JO, change=_change(), actor=SUPER, now=NOW)
        await s.commit()
    assert await _welcomes() == []


async def test_a_new_active_user_gets_a_plain_bell_and_one_pending_approval_none():
    async with async_session() as s:
        await users.create_user(s, CC, "u-sam", change=_change(), actor=SUPER, now=NOW)
        await users.create_user(s, CC, "u-pat", change=_change(display_name="Pat", status="pending"),
                                actor=SUPER, now=NOW)
        await s.commit()
    [row] = await _welcomes()
    assert (row.kind, row.object_id, row.hold_until) == ("user_welcome", "u-sam", None)
    poster = _Poster()
    assert await _deliver(poster) == {"sent": 1}
    # chunk 268: a bell is only ever a bell; nothing is installed for anyone
    assert "install_first" not in poster.payloads[0]
    assert poster.payloads[0]["user_object_id"] == "u-sam"


async def test_activation_welcomes_and_a_restore_says_the_access_is_back_but_edits_say_nothing():
    async with async_session() as s:
        await users.create_user(s, CC, "u-pat", change=_change(display_name="Pat", status="pending"),
                                actor=SUPER, now=NOW)
        for minutes, change in ((1, users.UserChange(status="active")),
                                (2, users.UserChange(site_ids=("BRI",), role_code="admin")),
                                (3, users.UserChange(status="deactivated")),
                                (4, users.UserChange(status="active"))):
            await users.update_user(s, CC, "u-pat", change=change, actor=SUPER,
                                    now=NOW + timedelta(minutes=minutes))
        await s.commit()
    assert [(r.kind, r.title) for r in await _welcomes()] == [
        ("user_welcome", "You're invited to eSmart Eye"),
        ("access_restored", "Your eSmart Eye access has been restored")]


async def test_no_bell_when_the_developer_asks_for_none():
    await _person()
    assert await _welcomes() == []


def test_every_welcome_kind_bell_points_to_apps_in_the_teams_bar():
    for _title, text in (welcome.WORDS["user_welcome"], welcome.WORDS["access_restored"],
                         welcome.APPROVED_WORDS):
        assert text == "Open it from Apps (+) in your Teams bar, then pin it"
        assert len(text) <= bell.PREVIEW_CHARS


# ==================================================== 2. People: the newest welcome, and App removed


async def test_people_lists_the_newest_welcome_of_each_person():
    async with async_session() as s:
        await users.create_user(s, CC, "u-sam", change=_change(), actor=SUPER, now=NOW)
        await s.commit()
    await _deliver(_Poster(bell.Handed("refused", NOT_INSTALLED)))
    async with async_session() as s:
        shown = await welcome.latest_by_user(s, CC)
        [sam] = await users.list_users(s, CC)
    assert shown[sam.id] == {"status": "refused", "kind": "user_welcome", "reason": NOT_INSTALLED,
                             "at": NOW.isoformat()}
    assert users.user_payload(sam, ["BRI"], welcome=shown.get(sam.id))["welcome"]["status"] == "refused"
    assert users.user_payload(sam, ["BRI"])["welcome"] is None


async def test_a_bell_refused_as_not_installed_marks_the_app_removed_until_a_bell_gets_through():
    await _person()
    await _routine_bell("u-sam", "sent", None, NOW)
    await _routine_bell("u-sam", "refused", NOT_INSTALLED, NOW + timedelta(hours=1))
    async with async_session() as s:
        assert await welcome.app_removed_by_object_id(s, CC) == {
            "u-sam": (NOW + timedelta(hours=1)).isoformat()}
    await _routine_bell("u-sam", "sent", None, NOW + timedelta(hours=2))
    async with async_session() as s:
        assert await welcome.app_removed_by_object_id(s, CC) == {}


async def test_the_missing_bell_permission_of_a_person_without_the_app_says_the_app_was_removed():
    # Microsoft's answer seen live on 1 Dec 2026 after the owner uninstalled
    await _person()
    await _routine_bell("u-sam", "refused",
                        "Forbidden: Missing role permissions on the request. API requires one of "
                        "'TeamsActivity.Send, TeamsActivity.Send.User'.", NOW)
    async with async_session() as s:
        assert await welcome.app_removed_by_object_id(s, CC) == {"u-sam": NOW.isoformat()}


async def test_other_refusals_do_not_say_the_app_was_removed():
    await _person()
    await _routine_bell("u-sam", "refused", "Forbidden: the quiet hours", NOW)
    async with async_session() as s:
        assert await welcome.app_removed_by_object_id(s, CC) == {}


# ==================================================== 3. sending a welcome again


async def test_a_refused_welcome_is_sent_again_as_the_same_row_and_audited():
    async with async_session() as s:
        await users.create_user(s, CC, "u-sam", change=_change(), actor=SUPER, now=NOW)
        await s.commit()
    await _deliver(_Poster(bell.Handed("refused", NOT_INSTALLED)))
    later = NOW + timedelta(hours=20)
    async with async_session() as s:
        [sam] = await users.list_users(s, CC)
        await welcome.resend(s, sam, actor=SUPER, now=later)
        await s.commit()
        events = await audit.recent_events(s, CC, limit=5)
    [row] = await _welcomes()
    assert (row.status, row.attempts, row.error) == ("queued", 0, None)
    assert any(e.action == "access.welcome_resent" for e in events)
    # a day-old welcome sent again is not dropped as too old to send late
    assert await _deliver(_Poster(), now=later + timedelta(minutes=1)) == {"sent": 1}


async def test_a_sent_or_queued_welcome_is_never_sent_twice():
    async with async_session() as s:
        await users.create_user(s, CC, "u-sam", change=_change(), actor=SUPER, now=NOW)
        await s.commit()
        [sam] = await users.list_users(s, CC)
        with pytest.raises(ValueError, match="on its way"):
            await welcome.resend(s, sam, actor=SUPER, now=NOW)
    await _deliver(_Poster())
    async with async_session() as s:
        [sam] = await users.list_users(s, CC)
        with pytest.raises(ValueError, match="already delivered"):
            await welcome.resend(s, sam, actor=SUPER, now=NOW)
    assert len(await _welcomes()) == 1


async def test_a_pending_invite_is_sent_the_install_link_not_a_bell():
    async with async_session() as s:
        await users.invite_user(s, CC, JO, change=_change(), actor=SUPER, now=NOW)
        await s.commit()
        [jo] = await users.list_users(s, CC)
        with pytest.raises(ValueError, match="install link"):
            await welcome.resend(s, jo, actor=SUPER, now=NOW)
    assert await _welcomes() == []


async def test_an_admin_sends_a_refused_welcome_again_and_a_supervisor_may_not():
    await _admin()
    await _person("u-sup", "Sue Super")
    async with async_session() as s:
        await users.create_user(s, CC, "u-sam", change=_change(display_name="Sam Super"), actor=SUPER,
                                now=NOW)
        await s.commit()
    await _deliver(_Poster(bell.Handed("refused", NOT_INSTALLED)))
    mirror = InMemoryMirrorWriter()
    with pytest.raises(Refused):
        await admin_commands.run(_job("u-sup", "access_resend_welcome", {"object_id": "u-sam"}),
                                 mirror=mirror, now=NOW)
    outcome = await admin_commands.run(_job("u-ada", "access_resend_welcome", {"object_id": "u-sam"}),
                                       mirror=mirror, now=NOW)
    assert outcome.text == "welcome sent again to Sam Super"
    listing = json.loads(mirror.items[(f"EYE#{CC}", "USERS")].payload_json)["users"]
    assert next(u for u in listing if u["object_id"] == "u-sam")["welcome"]["status"] == "queued"


# ==================================================== 4. the install link (chunk 268)


def test_the_install_link_opens_the_install_dialog_for_the_catalogue_app_in_the_persons_tenant():
    link = invite_link.install_link("0e53e5bd-6837-4922-8777-17ae1e57d04e", "91829ad9-eac7")
    assert link == ("https://teams.microsoft.com/l/app/0e53e5bd-6837-4922-8777-17ae1e57d04e"
                    "?tenantId=91829ad9-eac7")


def test_the_invite_text_says_where_to_add_it_and_to_pin_it():
    assert invite_link.invite_text("https://teams.microsoft.com/l/app/x?tenantId=t") == (
        "You're invited to eSmart Eye. Add it in Teams: https://teams.microsoft.com/l/app/x"
        "?tenantId=t . When it opens, follow the two steps to pin it.")


async def test_the_link_for_a_person_uses_the_directory_of_their_email_domain():
    async with async_session() as s:
        s.add(TeamsTenantBinding(tenant_id="tenant-262-other", customer_code=CC, enabled=True,
                                 email_domains=[]))
        await s.commit()
        link = await invite_link.link_for(s, CC, JO, app_id="app-1")
    assert link == "https://teams.microsoft.com/l/app/app-1?tenantId=tenant-262"


async def test_recording_a_sent_link_remembers_it_on_a_signed_in_person_and_rings_nothing():
    await _person()
    later = NOW + timedelta(hours=3)
    async with async_session() as s:
        [sam] = await users.list_users(s, CC)
        await welcome.record_install_link_sent(s, sam, actor=SUPER, now=later)
        await s.commit()
        [sam] = await users.list_users(s, CC)
        payload = (await access_records.record_for_user(s, sam)).as_payload()
        events = await audit.recent_events(s, CC, limit=5)
    # the moment travels to the page, which shows the pin screen again after it (chunk 266)
    assert sam.app_readded_at == later and payload["app_readded_at"] == later.isoformat()
    assert any(e.action == "access.install_link_sent" for e in events)
    assert await _welcomes() == []


async def test_recording_a_link_sent_to_an_invite_is_audited_only():
    async with async_session() as s:
        await users.invite_user(s, CC, JO, change=_change(), actor=SUPER, now=NOW)
        await s.commit()
        [jo] = await users.list_users(s, CC)
        await welcome.record_install_link_sent(s, jo, actor=SUPER, now=NOW)
        await s.commit()
        [jo] = await users.list_users(s, CC)
        events = await audit.recent_events(s, CC, limit=5)
    assert jo.app_readded_at is None
    assert any(e.action == "access.install_link_sent" for e in events)


async def test_an_admin_records_a_sent_link_by_command_and_a_supervisor_may_not():
    await _admin()
    await _person("u-sup", "Sue Super")
    await _person()
    with pytest.raises(Refused):
        await admin_commands.run(_job("u-sup", "access_install_link_sent", {"object_id": "u-sam"}),
                                 mirror=InMemoryMirrorWriter(), now=NOW)
    outcome = await admin_commands.run(_job("u-ada", "access_install_link_sent", {"object_id": "u-sam"}),
                                       mirror=InMemoryMirrorWriter(), now=NOW)
    assert outcome.text == "install link sent to Sam Super"


def test_the_app_remembers_when_the_pin_tip_was_last_confirmed():
    stamp = "2026-12-01T15:20:00+00:00"
    assert areas.validate("app", {"pin_tip_seen_at": stamp}) == {"pin_tip_seen_at": stamp}
    assert areas.defaults("app")["pin_tip_seen_at"] is None


# ==================================================== 5. the person's directory


async def test_a_signed_in_person_whose_directory_is_unknown_is_reached_through_their_email_domain():
    # found live on 1 Dec 2026: after the owner's claim their directory was not known yet, and a
    # routine bell (addressed by object id) was refused with two directories bound
    async with async_session() as s:
        s.add(TeamsTenantBinding(tenant_id="tenant-262-other", customer_code=CC, enabled=True,
                                 email_domains=[]))
        await s.commit()
    await _person(email="sam@cust262.example")
    await _routine_bell("u-sam", "queued", None, NOW)
    poster = _Poster()
    assert await _deliver(poster) == {"sent": 1}
    assert poster.payloads[0]["tenant_id"] == TENANT
