"""Chunk 323: a person's Issues board, per company and site, and the stored theme choice.

The Issues page opens as a board of cards, one per kind of issue (edge step 126, owner 9 Dec
2026). Which kinds a person shows is their own choice, kept per live WMS company and per site,
so Brighton and All sites each keep their own board. `issues_board.boards` holds it, keyed
"<company>|<site>"; a key that is not there means "never customized", and the page then shows
every kind with something open. The same chunk lets `app.appearance` be stored: the theme switch
(edge step 117) has written it since 7 Dec and every save was refused.

Pinned here
-----------
    shape         {"boards": {"915|BRI": {"kinds": [...]}}}, every key "<company>|<site>"
    own           a person's alone: a role or the whole customer cannot hold it
    per scope     saving one board leaves the person's other boards as they were
    devices       stored on the server, so a second read returns it, and it reaches the mirror
    refused       a bad key, an unknown field, too many boards or kinds: refused, nothing stored
    reset         resetting the area takes every board away
    apart         saving a board leaves the person's app settings and saved views as they were
    appearance    "teams", "light" or "dusk", no default, saved beside the site in one command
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

CC = "test_c323"
NOW = datetime(2026, 12, 9, 21, 0, tzinfo=timezone.utc)
SUPER = users.Actor.system("superadmin")
BRI = {"kinds": ["count_gap", "empty_location", "delivery_at_risk"]}
ALL = {"kinds": ["chronic_short"]}


async def _wipe() -> None:
    async with async_session() as s:
        await s.execute(delete(Preference).where(Preference.customer_code == CC))
        await s.execute(delete(Customer).where(Customer.customer_code == CC))
        await s.commit()


@pytest.fixture(autouse=True)
async def people():
    """A Picker of one site and an Admin of every site."""
    await _wipe()
    async with async_session() as db:
        db.add(Customer(customer_code=CC, display_name="C323"))
        db.add(TenantSite(customer_code=CC, site_id="BRI", name="Brighton", sort_order=1))
        await db.flush()
        for object_id, name, role, sites, all_sites in (("u-pic", "Pat Picker", "picker", ("BRI",), False),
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


async def _resolved(object_id: str) -> dict:
    async with async_session() as db:
        return await preferences.resolve(db, await access.access_record_for(db, CC, object_id))


async def _save(object_id: str, area: str, settings: dict, mirror=None):
    return await preferences.run(_job(object_id, "preference_set", {"area": area, "settings": settings}),
                                 mirror=mirror if mirror is not None else InMemoryMirrorWriter())


# --- the board ------------------------------------------------------------------------------


def test_a_board_is_kinds_per_company_and_site_and_starts_empty():
    assert areas.defaults("issues_board") == {"boards": {}}
    board = {"boards": {"915|BRI": BRI, "915|all": ALL}}
    assert areas.validate("issues_board", board) == board


def test_the_board_is_a_persons_own():
    assert areas.holders("issues_board") == ("user",)
    with pytest.raises(ValueError, match="belongs to a person"):
        areas.validate("issues_board", {"boards": {}}, "role")


@pytest.mark.parametrize("boards, field", [
    ({"BRI": BRI}, "boards"),                                    # no company
    ({"915|BRI|x": BRI}, "boards"),                              # three parts
    ({"915|": BRI}, "boards"),                                   # no site
    ({"915|BRI": {"kinds": ["Count Gap"]}}, "boards"),           # not a kind name
    ({"915|BRI": {"kinds": [], "sort": "a"}}, "boards"),         # unknown field
    ({"915|BRI": {"kinds": ["count_gap"] * 33}}, "boards"),      # too many kinds
    ({f"915|S{n}": ALL for n in range(61)}, "boards"),           # too many boards
])
def test_a_bad_board_is_refused(boards, field):
    with pytest.raises(ValueError) as refused:
        areas.validate("issues_board", {"boards": boards})
    assert str(refused.value).startswith(field)


async def test_a_person_saves_a_board_and_another_device_reads_it():
    mirror = InMemoryMirrorWriter()
    assert (await _resolved("u-pic"))["issues_board"] == {"boards": {}}
    await _save("u-pic", "issues_board", {"boards": {"915|BRI": BRI}}, mirror)
    assert (await _resolved("u-pic"))["issues_board"]["boards"] == {"915|BRI": BRI}
    row = json.loads(mirror.items[(f"EYE#{CC}", "USER#u-pic#PREFS")].payload_json)
    assert row["areas"]["issues_board"]["boards"]["915|BRI"] == BRI
    # a person's alone
    assert (await _resolved("u-adm"))["issues_board"] == {"boards": {}}


async def test_the_page_sends_every_board_and_each_keeps_its_own_kinds():
    await _save("u-adm", "issues_board", {"boards": {"915|BRI": BRI}})
    await _save("u-adm", "issues_board", {"boards": {"915|BRI": BRI, "915|all": ALL}})
    boards = (await _resolved("u-adm"))["issues_board"]["boards"]
    assert boards == {"915|BRI": BRI, "915|all": ALL}


async def test_a_bad_board_is_refused_and_nothing_is_stored():
    with pytest.raises(Refused):
        await _save("u-pic", "issues_board", {"boards": {"BRI": BRI}})
    assert (await _resolved("u-pic"))["issues_board"] == {"boards": {}}


async def test_resetting_the_board_takes_every_board_away():
    await _save("u-pic", "issues_board", {"boards": {"915|BRI": BRI}})
    await preferences.run(_job("u-pic", "preference_reset", {"area": "issues_board"}),
                          mirror=InMemoryMirrorWriter())
    assert (await _resolved("u-pic"))["issues_board"] == {"boards": {}}


async def test_the_board_is_kept_apart_from_app_settings_and_saved_views():
    saved = {"use": "v1", "views": [{"id": "v1", "name": "Mine", "settings": {"kinds": ["count_gap"]}}]}
    await _save("u-pic", "advisories", saved)
    await _save("u-pic", "app", {"view": "detailed"})
    before = await _resolved("u-pic")
    await _save("u-pic", "issues_board", {"boards": {"915|BRI": BRI}})
    after = await _resolved("u-pic")
    assert after["advisories"] == before["advisories"] and after["app"] == before["app"]


# --- the theme ------------------------------------------------------------------------------


def test_the_appearance_is_teams_light_or_dusk_and_has_no_default():
    for value in ("teams", "light", "dusk"):
        assert areas.validate("app", {"appearance": value}) == {"appearance": value}
    assert areas.defaults("app")["appearance"] is None
    with pytest.raises(ValueError) as refused:
        areas.validate("app", {"appearance": "neon"})
    assert str(refused.value).startswith("appearance:")


async def test_the_theme_saved_beside_the_site_no_longer_takes_the_site_down():
    # 9 Dec 2026: both in one 0.8 s window went out as one command and the theme refused both
    await _save("u-pic", "app", {"appearance": "dusk", "default_site": "BRI"})
    app = (await _resolved("u-pic"))["app"]
    assert app["appearance"] == "dusk" and app["default_site"] == "BRI"
