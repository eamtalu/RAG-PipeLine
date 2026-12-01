"""Chunk 262: the welcome bell. A person who is invited, created or given their access back gets
eSmart Eye installed for them and one bell that opens Home (owner's design, 29 Nov 2026).

Microsoft sends a bell only to a person who has the app, so the edge installs the catalogue app
first (`install_first`); an invited person has no object id yet, so they are reached by their
email. People shows what became of the welcome, and an Admin can send a failed one again.

Pinned here
-----------
    queued         an invite (by email), a new active user (by object id), a pending user
                   activated (welcome) and a deactivated or dormant one restored ("restored")
    not queued     a role or site edit, a user created as pending approval, --no-welcome
    delivered      install_first, the email as the person for an invite, no quiet hours wait
    shown          People lists the newest welcome of each person: status, reason, when
    sent again     only a refused, failed, expired or unconfigured welcome, as the same row, so
                   a person never gets two; audited
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import delete, select

from app.config.database import async_session
from app.persistence.models.customer import Customer
from app.persistence.models.teams_binding import TeamsTenantBinding
from app.persistence.models.teams_notification import TeamsNotification
from app.persistence.models.tenant_site import TenantSite
from app.services.access import audit
from app.services.access.people import users, welcome
from app.services.teams import bell

CC = "test_c262"
TENANT = "tenant-262"
NOW = datetime(2026, 11, 30, 10, 0, tzinfo=timezone.utc)
SUPER = users.Actor.system("superadmin")
JO = "jo@cust262.example"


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


# ==================================================== 1. queued, and when not


async def test_an_invite_queues_one_welcome_to_the_email_that_installs_the_app():
    async with async_session() as s:
        await users.invite_user(s, CC, JO, change=_change(), actor=SUPER, now=NOW)
        await s.commit()
    [row] = await _welcomes()
    assert (row.kind, row.object_id, row.email, row.status) == ("user_welcome", None, JO, "queued")
    assert row.title == "You're invited to eSmart Eye" and row.tab == "home"
    poster = _Poster()
    assert await _deliver(poster) == {"sent": 1}
    assert poster.payloads[0]["user_object_id"] == JO and poster.payloads[0]["install_first"] is True
    assert poster.payloads[0]["tenant_id"] == TENANT and poster.payloads[0]["kind"] == "user_welcome"


async def test_a_new_active_user_is_welcomed_by_object_id_and_one_pending_approval_is_not():
    async with async_session() as s:
        await users.create_user(s, CC, "u-sam", change=_change(), actor=SUPER, now=NOW)
        await users.create_user(s, CC, "u-pat", change=_change(display_name="Pat", status="pending"),
                                actor=SUPER, now=NOW)
        await s.commit()
    [row] = await _welcomes()
    assert (row.kind, row.object_id, row.email) == ("user_welcome", "u-sam", None)
    poster = _Poster()
    await _deliver(poster)
    assert poster.payloads[0]["user_object_id"] == "u-sam" and poster.payloads[0]["install_first"]


async def test_activation_welcomes_and_a_restore_says_the_access_is_back_but_edits_say_nothing():
    async with async_session() as s:
        await users.create_user(s, CC, "u-pat", change=_change(display_name="Pat", status="pending"),
                                actor=SUPER, now=NOW)
        await users.update_user(s, CC, "u-pat", change=users.UserChange(status="active"),
                                actor=SUPER, now=NOW + timedelta(minutes=1))
        await users.update_user(s, CC, "u-pat", change=users.UserChange(site_ids=("BRI",), role_code="admin"),
                                actor=SUPER, now=NOW + timedelta(minutes=2))
        await users.update_user(s, CC, "u-pat", change=users.UserChange(status="deactivated"),
                                actor=SUPER, now=NOW + timedelta(minutes=3))
        await users.update_user(s, CC, "u-pat", change=users.UserChange(status="active"),
                                actor=SUPER, now=NOW + timedelta(minutes=4))
        await s.commit()
    rows = await _welcomes()
    assert [(r.kind, r.title) for r in rows] == [
        ("user_welcome", "You're invited to eSmart Eye"),
        ("access_restored", "Your eSmart Eye access has been restored")]


async def test_no_welcome_when_the_developer_asks_for_none():
    async with async_session() as s:
        await users.invite_user(s, CC, JO, change=_change(), actor=SUPER, now=NOW, send_welcome=False)
        await users.create_user(s, CC, "u-sam", change=_change(display_name="Sam"), actor=SUPER, now=NOW,
                                send_welcome=False)
        await s.commit()
    assert await _welcomes() == []


async def test_a_welcome_does_not_wait_for_quiet_hours():
    async with async_session() as s:
        await users.create_user(s, CC, "u-sam", change=_change(), actor=SUPER, now=NOW)
        await s.commit()
    [row] = await _welcomes()
    assert row.hold_until is None


# ==================================================== 2. shown in People


async def test_people_lists_the_newest_welcome_of_each_person():
    async with async_session() as s:
        await users.invite_user(s, CC, JO, change=_change(), actor=SUPER, now=NOW)
        await s.commit()
    blocked = "install: Forbidden: App is blocked by app permission policy"
    await _deliver(_Poster(bell.Handed("refused", blocked)))
    async with async_session() as s:
        shown = await welcome.latest_by_user(s, CC)
        [jo] = await users.list_users(s, CC)
    assert shown[jo.id] == {"status": "refused", "kind": "user_welcome",
                            "reason": "install: Forbidden: App is blocked by app permission policy",
                            "at": NOW.isoformat()}
    payload = users.user_payload(jo, ["BRI"], welcome=shown.get(jo.id))
    assert payload["welcome"]["status"] == "refused"
    assert users.user_payload(jo, ["BRI"])["welcome"] is None


# ==================================================== 3. sent again


async def test_a_refused_welcome_is_sent_again_as_the_same_row_and_audited():
    async with async_session() as s:
        await users.invite_user(s, CC, JO, change=_change(), actor=SUPER, now=NOW)
        await s.commit()
    await _deliver(_Poster(bell.Handed("refused", "install: Forbidden")))
    later = NOW + timedelta(hours=20)
    async with async_session() as s:
        [jo] = await users.list_users(s, CC)
        await welcome.resend(s, jo, actor=SUPER, now=later)
        await s.commit()
    [row] = await _welcomes()
    assert (row.status, row.attempts, row.error) == ("queued", 0, None)
    # a day-old welcome sent again is not dropped as too old to send late
    assert await _deliver(_Poster(), now=later + timedelta(minutes=1)) == {"sent": 1}
    async with async_session() as s:
        events = await audit.recent_events(s, CC, limit=5)
    assert any(e.action == "access.welcome_resent" for e in events)


async def test_a_sent_or_queued_welcome_is_never_sent_twice():
    async with async_session() as s:
        await users.invite_user(s, CC, JO, change=_change(), actor=SUPER, now=NOW)
        await s.commit()
        [jo] = await users.list_users(s, CC)
        with pytest.raises(ValueError, match="on its way"):
            await welcome.resend(s, jo, actor=SUPER, now=NOW)
    await _deliver(_Poster())
    async with async_session() as s:
        [jo] = await users.list_users(s, CC)
        with pytest.raises(ValueError, match="already delivered"):
            await welcome.resend(s, jo, actor=SUPER, now=NOW)
    assert len(await _welcomes()) == 1


async def test_a_person_without_a_welcome_gets_a_fresh_one_on_send_again():
    async with async_session() as s:
        await users.invite_user(s, CC, JO, change=_change(), actor=SUPER, now=NOW, send_welcome=False)
        await s.commit()
        [jo] = await users.list_users(s, CC)
        await welcome.resend(s, jo, actor=SUPER, now=NOW)
        await s.commit()
    [row] = await _welcomes()
    assert (row.kind, row.email, row.status) == ("user_welcome", JO, "queued")


# ==================================================== 4. Send again from People


def _job(sender: str, payload: dict, kind: str = "access_resend_welcome"):
    import uuid as _uuid

    from app.services.teams.contracts import Command, QuestionJob
    return QuestionJob(job_id=f"j-{_uuid.uuid4()}", tenant_id=TENANT, customer_code=CC, conversation_id="c",
                       sender_object_id=sender, sender_name="Ada Admin", question="admin: resend",
                       source="tab", command=Command(kind=kind, by="Ada", payload=payload))


async def test_an_admin_sends_a_refused_welcome_again_and_a_supervisor_may_not():
    from app.services.access import admin_commands
    from app.services.teams.command_outcome import Refused
    from app.services.teams.mirror import InMemoryMirrorWriter

    async with async_session() as s:
        await users.create_user(s, CC, "u-ada", actor=SUPER, now=NOW, send_welcome=False,
                                change=users.UserChange(display_name="Ada Admin", role_code="admin",
                                                        all_sites=True))
        await users.create_user(s, CC, "u-sup", actor=SUPER, now=NOW, send_welcome=False,
                                change=_change(display_name="Sue Super"))
        await users.invite_user(s, CC, JO, change=_change(), actor=SUPER, now=NOW)
        await s.commit()
    await _deliver(_Poster(bell.Handed("refused", "install: Forbidden")))
    mirror = InMemoryMirrorWriter()
    with pytest.raises(Refused):
        await admin_commands.run(_job("u-sup", {"email": JO}), mirror=mirror, now=NOW)
    outcome = await admin_commands.run(_job("u-ada", {"email": JO}), mirror=mirror, now=NOW)
    assert outcome.text == "welcome sent again to Jo Bloggs"
    [row] = [r for r in await _welcomes() if r.email == JO]
    assert row.status == "queued"
    # People shows it on its way again at once
    import json
    listing = json.loads(mirror.items[(f"EYE#{CC}", "USERS")].payload_json)["users"]
    assert next(u for u in listing if u["email"] == JO)["welcome"]["status"] == "queued"
    with pytest.raises(Refused, match="on its way"):
        await admin_commands.run(_job("u-ada", {"email": JO}), mirror=mirror, now=NOW)


# ==================================================== 5. which directory an invite is reached in
# Found live on 1 Dec 2026: tmp-live is bound to two directories, and the owner's own invite was
# refused with "this person's Microsoft directory is not known yet", because an invited person
# has never signed in. Their email domain names the directory: inviting already requires it.


async def test_an_invite_is_reached_in_the_directory_its_email_domain_belongs_to():
    async with async_session() as s:
        s.add(TeamsTenantBinding(tenant_id="tenant-262-other", customer_code=CC, enabled=True,
                                 email_domains=[]))
        await s.commit()
        await users.invite_user(s, CC, JO, change=_change(), actor=SUPER, now=NOW)
        await s.commit()
    poster = _Poster()
    assert await _deliver(poster) == {"sent": 1}
    assert poster.payloads[0]["tenant_id"] == TENANT


# ==================================================== 6. app removed, and re-add (chunk 263)
# Owner's decision of 1 Dec 2026 (Q1 b): when Microsoft refuses a person's bell because the app
# is not installed, People says "App removed" and an Admin can re-add the app and notify them.

NOT_INSTALLED = ("NotFound: Failed to find Teams application 'app-1' within the recipient's "
                 "installed applications")


async def _routine_bell(object_id: str, status: str, error: str | None, at) -> None:
    import uuid as _uuid
    async with async_session() as s:
        s.add(TeamsNotification(id=_uuid.uuid4(), customer_code=CC, object_id=object_id,
                                kind="routine_ran", subject_id=str(_uuid.uuid4()), title="Open picks",
                                text="", tab="routines", status=status, error=error, attempts=0,
                                created_at=at))
        await s.commit()


async def _sam() -> None:
    async with async_session() as s:
        await users.create_user(s, CC, "u-sam", change=_change(display_name="Sam Super"), actor=SUPER,
                                now=NOW, send_welcome=False)
        await s.commit()


async def test_a_bell_refused_as_not_installed_marks_the_app_removed_until_a_bell_gets_through():
    await _sam()
    await _routine_bell("u-sam", "sent", None, NOW)
    await _routine_bell("u-sam", "refused", NOT_INSTALLED, NOW + timedelta(hours=1))
    async with async_session() as s:
        assert await welcome.app_removed_by_object_id(s, CC) == {
            "u-sam": (NOW + timedelta(hours=1)).isoformat()}
        [sam] = await users.list_users(s, CC)
        payload = users.user_payload(sam, ["BRI"], app_removed_at=(NOW + timedelta(hours=1)).isoformat())
    assert payload["app_removed_at"] == (NOW + timedelta(hours=1)).isoformat()
    # a later bell that reaches them means the app is back
    await _routine_bell("u-sam", "sent", None, NOW + timedelta(hours=2))
    async with async_session() as s:
        assert await welcome.app_removed_by_object_id(s, CC) == {}


async def test_the_missing_bell_permission_of_a_person_without_the_app_says_the_app_was_removed():
    # Microsoft's answer seen live on 1 Dec 2026 after the owner uninstalled: the bell permission
    # exists for a person only while the app is installed for them
    await _sam()
    await _routine_bell("u-sam", "refused",
                        "Forbidden: Missing role permissions on the request. API requires one of "
                        "'TeamsActivity.Send, TeamsActivity.Send.User'. Roles on the request "
                        "'TeamsAppInstallation.ReadWriteSelfForUser.All'.", NOW)
    async with async_session() as s:
        assert await welcome.app_removed_by_object_id(s, CC) == {"u-sam": NOW.isoformat()}


async def test_other_refusals_do_not_say_the_app_was_removed():
    await _sam()
    await _routine_bell("u-sam", "refused", "Forbidden: the quiet hours", NOW)
    await _routine_bell("u-sam", "refused", "install: Forbidden: App is blocked by app permission policy",
                        NOW + timedelta(minutes=1))
    async with async_session() as s:
        assert await welcome.app_removed_by_object_id(s, CC) == {}


async def test_re_adding_the_app_queues_one_welcome_that_installs_and_says_it_is_back():
    await _sam()
    await _routine_bell("u-sam", "refused", NOT_INSTALLED, NOW)
    later = NOW + timedelta(hours=3)
    async with async_session() as s:
        [sam] = await users.list_users(s, CC)
        await welcome.readd_app(s, sam, actor=SUPER, now=later)
        await s.commit()
        with pytest.raises(ValueError, match="on its way"):
            await welcome.readd_app(s, sam, actor=SUPER, now=later)
        events = await audit.recent_events(s, CC, limit=5)
    [row] = [r for r in await _welcomes() if r.kind == "user_welcome"]
    assert (row.object_id, row.title, row.status) == ("u-sam", "eSmart Eye is back in your Teams", "queued")
    assert any(e.action == "access.app_readded" for e in events)
    poster = _Poster()
    await _deliver(poster, now=later)
    assert poster.payloads[0]["install_first"] is True and poster.payloads[0]["user_object_id"] == "u-sam"


async def test_re_adding_needs_a_signed_in_active_person():
    async with async_session() as s:
        await users.invite_user(s, CC, JO, change=_change(), actor=SUPER, now=NOW, send_welcome=False)
        await s.commit()
        [jo] = await users.list_users(s, CC)
        with pytest.raises(ValueError, match="not signed in"):
            await welcome.readd_app(s, jo, actor=SUPER, now=NOW)


async def test_an_admin_re_adds_the_app_by_command():
    from app.services.access import admin_commands
    from app.services.teams.mirror import InMemoryMirrorWriter

    async with async_session() as s:
        await users.create_user(s, CC, "u-ada", actor=SUPER, now=NOW, send_welcome=False,
                                change=users.UserChange(display_name="Ada Admin", role_code="admin",
                                                        all_sites=True))
        await s.commit()
    await _sam()
    await _routine_bell("u-sam", "refused", NOT_INSTALLED, NOW)
    mirror = InMemoryMirrorWriter()
    job = _job("u-ada", {"object_id": "u-sam"}, kind="access_readd_app")
    outcome = await admin_commands.run(job, mirror=mirror, now=NOW + timedelta(minutes=5))
    assert outcome.text == "eSmart Eye re-added for Sam Super; they get a bell when it is in"
    import json
    listing = json.loads(mirror.items[(f"EYE#{CC}", "USERS")].payload_json)["users"]
    sam = next(u for u in listing if u["object_id"] == "u-sam")
    assert sam["app_removed_at"] == NOW.isoformat() and sam["welcome"]["status"] == "queued"


async def test_a_signed_in_person_whose_directory_is_unknown_is_reached_through_their_email_domain():
    # found live on 1 Dec 2026: after the owner's claim their directory was not known yet, and a
    # routine bell (addressed by object id) was refused with two directories bound
    async with async_session() as s:
        s.add(TeamsTenantBinding(tenant_id="tenant-262-other", customer_code=CC, enabled=True,
                                 email_domains=[]))
        await users.create_user(s, CC, "u-sam", actor=SUPER, now=NOW, send_welcome=False,
                                change=_change(display_name="Sam", email="sam@cust262.example"))
        await s.commit()
    await _routine_bell("u-sam", "queued", None, NOW)
    poster = _Poster()
    assert await _deliver(poster) == {"sent": 1}
    assert poster.payloads[0]["tenant_id"] == TENANT


# ==================================================== 7. the pin screen again after a re-add (chunk 266)
# Owner's decision of 1 Dec 2026: after an Admin re-adds the app, the person sees "Pin eSmart Eye"
# once more. The access record says when the app was last re-added; the page compares it with
# when the person last pressed OK (preference app.pin_tip_seen_at).


async def test_a_re_add_is_remembered_on_the_user_and_travels_in_their_access_record():
    from app.services.access.authorization import records as access_records

    await _sam()
    later = NOW + timedelta(hours=3)
    async with async_session() as s:
        [sam] = await users.list_users(s, CC)
        assert (await access_records.record_for_user(s, sam)).as_payload()["app_readded_at"] is None
        await welcome.readd_app(s, sam, actor=SUPER, now=later)
        await s.commit()
        [sam] = await users.list_users(s, CC)
        payload = (await access_records.record_for_user(s, sam)).as_payload()
    assert sam.app_readded_at == later
    assert payload["app_readded_at"] == later.isoformat()


def test_the_app_remembers_when_the_pin_tip_was_last_confirmed():
    from app.services.preferences import areas

    stamp = "2026-12-01T15:20:00+00:00"
    assert areas.validate("app", {"pin_tip_seen_at": stamp}) == {"pin_tip_seen_at": stamp}
    assert areas.defaults("app")["pin_tip_seen_at"] is None


# ==================================================== 8. the bell says where to open the app (chunk 267)
# Owner's decision of 1 Dec 2026: a bell opens eSmart Eye inside Activity, where Teams shows no icon
# to pin, so every welcome-kind bell tells the person to open it from Apps (+), where it then shows
# in the bar, ready to pin.


def test_every_welcome_kind_bell_points_to_apps_in_the_teams_bar():
    lines = [welcome.WORDS["user_welcome"], welcome.WORDS["access_restored"], welcome.APPROVED_WORDS,
             welcome.READD_WORDS]
    for _title, text in lines:
        assert text == "Open it from Apps (+) in your Teams bar, then pin it"
        assert len(text) <= bell.PREVIEW_CHARS
