"""Chunk 310 (review follow-up c): an at-risk check or uncheck arriving on the queue is decided
from the sender's own access record, as every other command is. No record, a switched-off one,
or a role without run_actions is refused and nothing is written; with run_actions it is recorded.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from app.config.database import async_session
from app.persistence.models.analytics_at_risk import AnalyticsAtRiskDelivery
from app.persistence.models.tenant_site import TenantSite
from app.services.access.people import users
from app.services.analytics_at_risk import RULE_VERSION, delivery_store, model, state_store
from app.services.teams import commands
from app.services.teams.command_outcome import Refused
from app.services.teams.contracts import Command, QuestionJob
from tests import at_risk_fixtures as fx

CC = "test_c310"
DEP = datetime(2026, 10, 2, 10, 30, tzinfo=timezone.utc)
NOW = DEP - timedelta(minutes=90)
SUPER = users.Actor.system("superadmin")


@pytest.fixture(autouse=True)
async def board():
    await fx.wipe(CC)
    await fx.seed_tenant(CC)
    async with async_session() as db:
        db.add(TenantSite(customer_code=CC, site_id="BRI", name="Brighton", sort_order=1))
        await db.commit()
        state = model.DeliveryState(
            delivery_number="risk", route="BRI03", customer_name="BOK SHOP HORSHAM",
            customer_number="10567", departure_at=DEP, lines_expected=5, lines_confirmed=5,
            lines_picked=5, lines_short=0, packages_created=2, packages_loaded=1,
            last_pick_at=DEP - timedelta(hours=4), last_load_at=DEP - timedelta(hours=3))
        await delivery_store.apply(db, CC, [state], now=NOW, tz=fx.LONDON,
                                   clock_for=fx.clock_before_departure(60), rule_version=RULE_VERSION)
        await state_store.touch(db, CC, last_evaluated_at=NOW, open_rows=1)
        await db.commit()
    yield
    await fx.wipe(CC)


async def _user(object_id: str, role_code: str, *, active: bool = True) -> None:
    async with async_session() as db:
        await users.create_user(db, CC, object_id, actor=SUPER, now=NOW,
                                change=users.UserChange(display_name="Test Person", role_code=role_code,
                                                        site_ids=("BRI",)))
        if not active:
            await users.update_user(db, CC, object_id, actor=SUPER, now=NOW,
                                    change=users.UserChange(status="deactivated"))
        await db.commit()


def _job(sender: str, kind: str = "at_risk_check") -> QuestionJob:
    return QuestionJob(job_id="job-310", tenant_id="t", customer_code=CC, conversation_id="conv-310",
                       question="mark checked", sender_object_id=sender, sender_name="Test Person",
                       source="tab", command=Command(kind=kind, delivery_number="risk", by="Test Person"))


async def _checked_by() -> str | None:
    async with async_session() as db:
        row = await db.scalar(select(AnalyticsAtRiskDelivery).where(AnalyticsAtRiskDelivery.customer_code == CC))
    return row.checked_by


async def test_a_sender_with_no_access_record_is_refused_and_nothing_is_written():
    with pytest.raises(Refused, match="no access record"):
        await commands.run_command(_job("u-stranger"))
    assert await _checked_by() is None


async def test_a_role_without_run_actions_is_refused_for_check_and_uncheck():
    await _user("u-pick", "picker")
    for kind in ("at_risk_check", "at_risk_uncheck"):
        with pytest.raises(Refused, match="run_actions is not allowed"):
            await commands.run_command(_job("u-pick", kind))
    assert await _checked_by() is None


async def test_a_switched_off_person_is_refused():
    await _user("u-gone", "supervisor", active=False)
    with pytest.raises(Refused):
        await commands.run_command(_job("u-gone"))
    assert await _checked_by() is None


async def test_a_person_with_run_actions_checks_and_unchecks():
    await _user("u-sup", "supervisor")
    assert await commands.run_command(_job("u-sup")) == "checked · delivery risk · Test Person"
    assert await _checked_by() == "Test Person"
    assert await commands.run_command(_job("u-sup", "at_risk_uncheck")) == (
        "check removed · delivery risk · Test Person")
    assert await _checked_by() is None


# ---------------------------------------------- an undefined permission value refuses (chunk 310)

def _record(**capabilities: str):
    from app.services.access.authorization.records import AccessRecord

    return AccessRecord(CC, "u-1", "Sam", "supervisor", "Supervisor", "active", False, ("BRI",), capabilities)


def test_an_unknown_permission_value_is_refused_not_allowed():
    from app.services.access.authorization.records import decide

    decision = decide(_record(ask="maybe"), "ask")
    assert decision.outcome == "refused" and "ask is not allowed" in decision.reason
    assert decide(_record(ask="Allowed"), "ask", "BRI").outcome == "refused"


def test_the_known_permission_values_keep_their_backend_meaning():
    from app.services.access.authorization.records import decide

    record = _record(ask="allowed", export="with_approval", approve="no")
    assert decide(record, "ask", "BRI").outcome == "allowed"
    # chunk 277: the backend refuses a stray "with_approval" (the edge says needs_approval)
    assert decide(record, "export").outcome == "refused"
    assert decide(record, "approve").outcome == "refused"
