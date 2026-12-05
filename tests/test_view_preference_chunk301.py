"""Chunk 301 (eSmart Eye v2, phase 1): a person's Simple or Detailed view is their own setting.

The v2 side menu has a Simple | Detailed switch that is "stored per person, applies to all
pages". A person's `app` settings refuse a field they do not know, so the choice had nowhere to
live on the server and would have stayed in one browser. From this chunk `app.view` holds it.
It is nothing but a display choice: it has no default here (the page uses the role's until the
person chooses), it is kept apart from a page's saved views, and it changes no permission.

Pinned here
-----------
    values       "simple" or "detailed" ; anything else is refused and nothing is stored
    no default   unset is None, so the page can tell "not chosen yet" from a choice
    own          it resolves for the person who set it, in their row, and nobody else's
    devices      it is stored on the server, so a second read (another device) returns it
    reset        resetting the app settings takes the choice away again
    apart        saving it leaves the person's saved views of a page as they were
    no rights    the person's access record is the same before and after
"""
import json
import uuid
from datetime import datetime, timezone

import pytest
from sqlalchemy import delete

from app.config.database import async_session
from app.persistence.models.customer import Customer
from app.persistence.models.preference import Preference
from app.persistence.models.tenant_site import TenantSite
from app.services import access, preferences
from app.services.access.people import users
from app.services.preferences import areas
from app.services.teams.command_outcome import Refused
from app.services.teams.contracts import Command, QuestionJob
from app.services.teams.mirror import InMemoryMirrorWriter

CC = "test_c301"
NOW = datetime(2026, 12, 5, 9, 0, tzinfo=timezone.utc)
SUPER = users.Actor.system("superadmin")
VIEW = {"id": "v1", "name": "Morning check",
        "settings": {"kinds": ["count_gap"], "severities": ["high"], "group_by": "area"}}


async def _wipe() -> None:
    async with async_session() as s:
        await s.execute(delete(Preference).where(Preference.customer_code == CC))
        await s.execute(delete(Customer).where(Customer.customer_code == CC))
        await s.commit()


@pytest.fixture(autouse=True)
async def people():
    """A Picker of one site and an Admin: the two ends of what a role may do."""
    await _wipe()
    async with async_session() as db:
        db.add(Customer(customer_code=CC, display_name="C301"))
        db.add(TenantSite(customer_code=CC, site_id="AAA", name="Alpha", sort_order=1))
        await db.flush()
        for object_id, name, role, sites, all_sites in (("u-pic", "Pat Picker", "picker", ("AAA",), False),
                                                        ("u-adm", "Ada Admin", "admin", (), True)):
            await users.create_user(db, CC, object_id, actor=SUPER, now=NOW, change=users.UserChange(
                display_name=name, role_code=role, site_ids=sites, all_sites=all_sites))
        await db.commit()
    yield
    await _wipe()


def _job(sender: str, kind: str, payload: dict) -> QuestionJob:
    return QuestionJob(job_id=f"j-{uuid.uuid4()}", tenant_id="t", customer_code=CC,
                       conversation_id="c", sender_object_id=sender, sender_name=sender,
                       question=f"preferences: {kind}", source="tab",
                       command=Command(kind=kind, by=sender, payload=payload))


async def _record(object_id: str):
    async with async_session() as db:
        return await access.access_record_for(db, CC, object_id)


async def _resolved(object_id: str) -> dict:
    async with async_session() as db:
        return await preferences.resolve(db, await access.access_record_for(db, CC, object_id))


async def _set_view(object_id: str, view, mirror=None):
    return await preferences.run(_job(object_id, "preference_set", {"area": "app", "settings": {"view": view}}),
                                 mirror=mirror if mirror is not None else InMemoryMirrorWriter())


def test_the_view_is_simple_or_detailed_and_has_no_default():
    assert areas.validate("app", {"view": "simple"}) == {"view": "simple"}
    assert areas.validate("app", {"view": "detailed"}) == {"view": "detailed"}
    assert areas.defaults("app")["view"] is None
    with pytest.raises(ValueError) as refused:
        areas.validate("app", {"view": "compact"})
    assert str(refused.value).startswith("view:")


async def test_a_person_saves_their_view_and_another_device_reads_it():
    mirror = InMemoryMirrorWriter()
    assert (await _resolved("u-pic"))["app"]["view"] is None
    await _set_view("u-pic", "detailed", mirror)
    # a second read is what another device or Teams client gets: the server holds it
    assert (await _resolved("u-pic"))["app"]["view"] == "detailed"
    row = json.loads(mirror.items[(f"EYE#{CC}", "USER#u-pic#PREFS")].payload_json)
    assert row["areas"]["app"]["view"] == "detailed" and row["own"]["app"] == {"view": "detailed"}
    # it is this person's alone
    assert (await _resolved("u-adm"))["app"]["view"] is None
    await _set_view("u-pic", "simple", mirror)
    assert (await _resolved("u-pic"))["app"]["view"] == "simple"


async def test_a_wrong_view_is_refused_and_nothing_is_stored():
    with pytest.raises(Refused):
        await _set_view("u-pic", "compact")
    assert (await _resolved("u-pic"))["app"]["view"] is None


async def test_resetting_the_app_settings_takes_the_choice_away():
    await _set_view("u-pic", "detailed")
    await preferences.run(_job("u-pic", "preference_reset", {"area": "app"}), mirror=InMemoryMirrorWriter())
    assert (await _resolved("u-pic"))["app"]["view"] is None


async def test_the_view_is_kept_apart_from_a_pages_saved_views():
    mirror = InMemoryMirrorWriter()
    saved = {"use": "v1", "views": [VIEW]}
    await preferences.run(_job("u-pic", "preference_set", {"area": "advisories", "settings": saved}), mirror=mirror)
    before = (await _resolved("u-pic"))["advisories"]
    await _set_view("u-pic", "detailed", mirror)
    after = await _resolved("u-pic")
    assert after["advisories"] == before and after["advisories"]["use"] == "v1"
    assert "view" not in after["advisories"]


async def test_saving_a_view_changes_no_permission():
    for object_id in ("u-pic", "u-adm"):
        before = await _record(object_id)
        await _set_view(object_id, "detailed")
        after = await _record(object_id)
        assert (after.role_code, after.all_sites, after.site_ids, after.capabilities) == (
            before.role_code, before.all_sites, before.site_ids, before.capabilities)
