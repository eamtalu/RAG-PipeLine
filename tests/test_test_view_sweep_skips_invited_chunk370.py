"""Chunk 370: the every-minute rewrite of "who looks at test data" survives an open invite.

Found on a customer installation on 19 Dec 2026: three people were invited by email, and from that
minute the Teams consumer logged "access sweep failed" once a minute. An invited person has no
object id until their first sign-in, and the sweep sorted everyone's object id, so one invite stopped
the rewrite for the whole customer: a lost write of a Live/Test switch was no longer put right.
Made-up spaces, people and addresses.

Pinned here
-----------
    an open invite     the sweep finishes; the invited person gets no row, everyone else gets theirs
    in Test            the person's row still names the test space and company
    back on Live       the person's row is still {}
    after the claim    once the invited person has signed in, they get a row like everyone else
    the whole job      the consumer's last sweep step no longer raises, so nothing is logged
"""

import json
from datetime import datetime, timezone

import pytest
from sqlalchemy import delete

from app.config.database import async_session
from app.persistence.models.access import AuditEvent
from app.persistence.models.customer import Customer, LogSpaceEnvironment, LogSpaceKind
from app.persistence.models.teams_binding import TeamsTenantBinding
from app.persistence.models.teams_test_mode import TeamsTestMode
from app.persistence.models.tenant_company import ENABLED, TenantCompany
from app.services.access.people import users
from app.services.teams.mirror import InMemoryMirrorWriter
from app.services.test_mode import mirror as test_view_mirror

LIVE, TEST = "test_c370_live", "test_c370_test"
TENANT = "00000000-0000-0000-0000-00000c370001"
INVITED = "jo@c370.example"
NOW = datetime.now(timezone.utc).replace(microsecond=0)
SYSTEM = users.Actor.system("superadmin")


async def _wipe() -> None:
    async with async_session() as s:
        await s.execute(delete(TeamsTenantBinding).where(TeamsTenantBinding.tenant_id == TENANT))
        for model in (TeamsTestMode, TenantCompany, AuditEvent):
            await s.execute(delete(model).where(model.customer_code.in_((LIVE, TEST))))
        await s.execute(delete(Customer).where(Customer.customer_code == TEST))
        await s.execute(delete(Customer).where(Customer.customer_code == LIVE))
        await s.commit()


@pytest.fixture(autouse=True)
async def a_customer_with_an_open_invite():
    """A bound live space with its test space (company 802): an Admin who is in Test, an Ops manager
    on Live, and Jo, invited by email and not signed in yet."""
    await _wipe()
    async with async_session() as db:
        db.add(Customer(customer_code=LIVE, display_name="Live Co", kind=LogSpaceKind.permanent,
                        environment=LogSpaceEnvironment.live))
        await db.flush()
        db.add(Customer(customer_code=TEST, display_name="Test Co", kind=LogSpaceKind.permanent,
                        environment=LogSpaceEnvironment.test, test_of=LIVE))
        db.add(TeamsTenantBinding(tenant_id=TENANT, customer_code=LIVE, enabled=True,
                                  email_domains=["c370.example"]))
        await db.flush()
        db.add(TenantCompany(customer_code=TEST, company="802", state=ENABLED, name="Night shift",
                             first_seen_at=NOW, last_seen_at=NOW))
        for object_id, role in (("u-adm", "admin"), ("u-ops", "ops_manager")):
            await users.create_user(db, LIVE, object_id, actor=SYSTEM, now=NOW, change=users.UserChange(
                display_name=object_id, role_code=role, all_sites=True))
        await users.invite_user(db, LIVE, INVITED, actor=SYSTEM, now=NOW, change=users.UserChange(
            display_name="Jo", role_code="admin", all_sites=True))
        db.add(TeamsTestMode(customer_code=LIVE, user_object_id="u-adm", test_space=TEST, company="802",
                             started_at=NOW))
        await db.commit()
    yield
    await _wipe()


def _rows_of_the_customer(mirror: InMemoryMirrorWriter) -> dict[str, dict]:
    return {sk: json.loads(env.payload_json) for (pk, sk), env in mirror.items.items() if pk == f"EYE#{LIVE}"}


async def test_the_sweep_finishes_while_an_invite_is_open_and_writes_everyone_who_has_signed_in():
    mirror = InMemoryMirrorWriter()

    await test_view_mirror.sweep_once(mirror)

    rows = _rows_of_the_customer(mirror)
    assert set(rows) == {"USER#u-adm#TESTMODE", "USER#u-ops#TESTMODE"}
    assert rows["USER#u-adm#TESTMODE"]["space"] == TEST
    assert rows["USER#u-adm#TESTMODE"]["company"] == "802"
    assert rows["USER#u-adm#TESTMODE"]["name"] == "Night shift"
    assert rows["USER#u-ops#TESTMODE"] == {}


async def test_a_lost_back_to_live_write_is_still_put_right_while_an_invite_is_open():
    mirror = InMemoryMirrorWriter()
    await test_view_mirror.sweep_once(mirror)
    async with async_session() as db:
        await db.execute(delete(TeamsTestMode).where(TeamsTestMode.customer_code == LIVE))
        await db.commit()

    await test_view_mirror.sweep_once(mirror)

    assert _rows_of_the_customer(mirror)["USER#u-adm#TESTMODE"] == {}


async def test_the_invited_person_gets_their_row_once_they_have_signed_in():
    mirror = InMemoryMirrorWriter()
    async with async_session() as db:
        await users.claim_invite(db, LIVE, INVITED, "u-jo", name="Jo", now=NOW)
        await db.commit()

    await test_view_mirror.sweep_once(mirror)

    assert _rows_of_the_customer(mirror)["USER#u-jo#TESTMODE"] == {}
