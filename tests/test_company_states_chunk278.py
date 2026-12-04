"""Chunk 278 (v2 phase 2, stage 2a): companies are discovered, then enabled by an Admin.

Every company a data space's rows carry is recorded by itself as "not configured". Nobody's
reads change in this stage; it only records, lists and lets an Admin decide. Live or Test comes
from the data space's stored environment, and a test space is offered to the live space it is
linked to (`customers.test_of`). No company number is special in the code: the fixtures use
numbers on purpose different from the real ones.

Pinned here
-----------
    discovery   each company seen becomes one "not configured" row; seen again, only its
                last-seen time moves; a row with no company is never a company
    decisions   discovery never changes a state or a name an Admin set
    overview    the live space's companies, each linked test space's, the proposal, and the
                calls that name no company; an unlinked space is not shown
    enabling    an Admin enables, disables and names; one audit line each
    live rule   a live space has one enabled company; a second needs the number typed again
    refusals    not an Admin; a space that is neither own nor linked; a company never seen
    link        only a permanent test space may be linked, and only to a permanent live space
    mirror      the Admin's row follows a change at once
"""
import json
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import delete, select

from app.config.database import async_session
from app.persistence.models.access import AuditEvent
from app.persistence.models.customer import Customer, LogSpaceEnvironment, LogSpaceKind
from app.persistence.models.job import Job
from app.persistence.models.log_transaction import LogTransaction, LogTransactionStatus
from app.persistence.models.tenant_company import TenantCompany
from app.services.access.people import users
from app.services.access.tenancy import companies
from app.services.teams.command_outcome import Refused
from app.services.teams.commands import run_command
from app.services.teams.contracts import Command, QuestionJob
from app.services.teams.mirror import InMemoryMirrorWriter
from app.services.teams.mirror_rows import KEY_LAYOUT

LIVE, TEST, OTHER = "test_c278_live", "test_c278_test", "test_c278_other"
SPACES = (LIVE, TEST, OTHER)
NOW = datetime.now(timezone.utc).replace(microsecond=0)
#: (space, company, warehouse, days ago); None company = a login or server check
CALLS = (
    (LIVE, "701", "AAA", 1), (LIVE, "701", "AAA", 2), (LIVE, "701", "BBB", 1),
    (LIVE, None, None, 1), (LIVE, None, None, 2),
    (TEST, "802", "AAA", 1), (TEST, "802", "AAA", 3), (TEST, "803", "AAA", 2),
    (OTHER, "999", "ZZZ", 1),
)


async def _wipe() -> None:
    async with async_session() as s:
        for model in (LogTransaction, Job):
            await s.execute(delete(model).where(model.customer_code.in_(SPACES)))
        # the linked space first, so the link never points at a missing row
        await s.execute(delete(Customer).where(Customer.customer_code.in_((TEST, OTHER))))
        await s.execute(delete(Customer).where(Customer.customer_code == LIVE))
        await s.commit()


async def _add_calls(db, calls) -> None:
    jobs: dict[str, uuid.UUID] = {}
    for space, company, warehouse, days in calls:
        if space not in jobs:
            job = Job(customer_code=space, filename="t.log", document_type="transaction_log",
                      storage_key=f"{space}/{uuid.uuid4().hex}/t.log", status="completed")
            db.add(job)
            await db.flush()
            jobs[space] = job.id
        at = NOW - timedelta(days=days)
        db.add(LogTransaction(customer_code=space, job_id=jobs[space], sealed=True, started_at=at,
                              ended_at=at, date=at.date(),
                              method="Pick" if company else "CheckOperator", company=company,
                              warehouse=warehouse, status=LogTransactionStatus.success))


@pytest.fixture(autouse=True)
async def spaces():
    """A live space, its linked test space and an unlinked test space; an Admin and an Ops
    manager in the live space; calls as CALLS says."""
    await _wipe()
    async with async_session() as db:
        db.add(Customer(customer_code=LIVE, display_name="Live Co", kind=LogSpaceKind.permanent,
                        environment=LogSpaceEnvironment.live))
        await db.flush()
        db.add(Customer(customer_code=TEST, display_name="Test Co", kind=LogSpaceKind.permanent,
                        environment=LogSpaceEnvironment.test, test_of=LIVE))
        db.add(Customer(customer_code=OTHER, display_name="Other", kind=LogSpaceKind.permanent,
                        environment=LogSpaceEnvironment.test))
        await db.flush()
        for object_id, role in (("u-adm", "admin"), ("u-ops", "ops_manager")):
            await users.create_user(
                db, LIVE, object_id, actor=users.Actor.system("superadmin"), now=NOW,
                change=users.UserChange(display_name=object_id, role_code=role, all_sites=True))
        await _add_calls(db, CALLS)
        await db.commit()
    yield
    await _wipe()


def _job(sender: str, payload: dict, space: str = LIVE) -> QuestionJob:
    return QuestionJob(job_id=f"j-{uuid.uuid4()}", tenant_id="t", customer_code=space,
                       conversation_id="c", sender_object_id=sender, sender_name=sender,
                       question="admin: company_set", source="tab",
                       command=Command(kind="company_set", by=sender, payload=payload))


async def _discover_all(now: datetime = NOW) -> None:
    async with async_session() as db:
        for space in SPACES:
            await companies.discover(db, space, now=now)
        await db.commit()


async def _rows(space: str) -> dict[str, TenantCompany]:
    async with async_session() as db:
        return {r.company: r for r in (await db.execute(select(TenantCompany).where(
            TenantCompany.customer_code == space))).scalars()}


async def _audit() -> list[tuple[str, str]]:
    async with async_session() as db:
        return [(e.action, e.text) for e in (await db.execute(select(AuditEvent).where(
            AuditEvent.customer_code == LIVE, AuditEvent.action.like("companies.%"))
            .order_by(AuditEvent.at, AuditEvent.text))).scalars()]


# ==================================================== 1. discovery

async def test_each_company_seen_becomes_one_not_configured_row():
    await _discover_all()
    live, test = await _rows(LIVE), await _rows(TEST)
    assert sorted(live) == ["701"] and sorted(test) == ["802", "803"]
    assert {r.state for r in (*live.values(), *test.values())} == {"not_configured"}
    assert live["701"].first_seen_at == NOW and live["701"].last_seen_at == NOW
    assert live["701"].name is None and live["701"].reviewed_by is None


async def test_seen_again_only_the_last_seen_time_moves_and_nothing_is_duplicated():
    await _discover_all()
    later = NOW + timedelta(hours=1)
    await _discover_all(now=later)
    live = await _rows(LIVE)
    assert sorted(live) == ["701"]
    assert live["701"].first_seen_at == NOW and live["701"].last_seen_at == later


async def test_discovery_never_changes_what_an_admin_decided():
    await _discover_all()
    await run_command(_job("u-adm", {"company": "701", "state": "enabled", "name": "Main"}))
    await _discover_all(now=NOW + timedelta(hours=2))
    row = (await _rows(LIVE))["701"]
    assert (row.state, row.name, row.reviewed_by) == ("enabled", "Main", "u-adm")


async def test_a_company_that_stops_arriving_keeps_its_row_and_its_last_seen_time():
    await _discover_all()
    async with async_session() as db:
        await db.execute(delete(LogTransaction).where(LogTransaction.customer_code == TEST,
                                                      LogTransaction.company == "803"))
        await db.commit()
    await _discover_all(now=NOW + timedelta(hours=3))
    test = await _rows(TEST)
    assert test["803"].last_seen_at == NOW and test["802"].last_seen_at == NOW + timedelta(hours=3)


# ==================================================== 2. the overview

async def test_the_overview_lists_the_live_space_its_test_spaces_and_what_names_no_company():
    await _discover_all()
    async with async_session() as db:
        view = await companies.overview(db, LIVE, now=NOW)
    assert view["space"] == {"code": LIVE, "name": "Live Co", "environment": "live"}
    assert [(c["company"], c["state"], c["warehouses"], c["calls"]) for c in view["companies"]] == [
        ("701", "not_configured", ["AAA", "BBB"], 3)]
    # one company and nothing enabled yet: it is proposed, never enabled by itself
    assert view["proposed_live"] == "701" and view["live_company"] is None
    assert [(t["code"], t["name"], [(c["company"], c["calls"]) for c in t["companies"]])
            for t in view["test_spaces"]] == [(TEST, "Test Co", [("802", 2), ("803", 1)])]
    # the unlinked test space is shown to nobody
    assert OTHER not in json.dumps(view)
    assert view["not_assigned"] == {"calls": 2, "by_method": [{"method": "CheckOperator", "calls": 2}],
                                    "days": 30}


async def test_two_companies_in_a_live_space_and_none_enabled_proposes_nothing():
    async with async_session() as db:
        await _add_calls(db, [(LIVE, "702", "AAA", 1)])
        await db.commit()
    await _discover_all()
    async with async_session() as db:
        view = await companies.overview(db, LIVE, now=NOW)
    assert view["proposed_live"] is None
    assert [c["company"] for c in view["companies"]] == ["701", "702"]


# ==================================================== 3. an Admin decides

async def test_an_admin_enables_the_live_company_and_names_it_with_one_audit_line():
    await _discover_all()
    outcome = await run_command(_job("u-adm", {"company": "701", "state": "enabled", "name": "Main"}))
    assert outcome.text == "Company 701 enabled · Main"
    row = (await _rows(LIVE))["701"]
    assert (row.state, row.name, row.reviewed_by) == ("enabled", "Main", "u-adm")
    assert await _audit() == [("companies.company_enabled", "u-adm: Company 701 enabled · Main")]
    async with async_session() as db:
        view = await companies.overview(db, LIVE, now=NOW)
    assert view["live_company"] == "701" and view["proposed_live"] is None


async def test_an_admin_enables_names_and_disables_a_company_of_the_linked_test_space():
    await _discover_all()
    await run_command(_job("u-adm", {"space": TEST, "company": "802", "state": "enabled",
                                     "name": "Training"}))
    # a test space may have several enabled companies
    await run_command(_job("u-adm", {"space": TEST, "company": "803", "state": "enabled"}))
    assert {c: r.state for c, r in (await _rows(TEST)).items()} == {"802": "enabled", "803": "enabled"}
    outcome = await run_command(_job("u-adm", {"space": TEST, "company": "802", "state": "disabled"}))
    assert outcome.text == "Company 802 disabled · Training"
    assert (await _rows(TEST))["802"].state == "disabled"
    # the audit lines sit with the live space, where the Admin's Audit tab reads them
    assert sorted(a for a, _ in await _audit()) == ["companies.company_disabled",
                                                    "companies.company_enabled",
                                                    "companies.company_enabled"]


async def test_a_name_alone_is_saved_without_changing_the_state():
    await _discover_all()
    outcome = await run_command(_job("u-adm", {"space": TEST, "company": "803", "name": "Pilot"}))
    assert outcome.text == "Company 803 named · Pilot"
    row = (await _rows(TEST))["803"]
    assert (row.state, row.name) == ("not_configured", "Pilot")


# ==================================================== 4. one live company

async def test_a_second_live_company_needs_the_number_typed_again_and_replaces_the_first():
    async with async_session() as db:
        await _add_calls(db, [(LIVE, "702", "AAA", 1)])
        await db.commit()
    await _discover_all()
    await run_command(_job("u-adm", {"company": "701", "state": "enabled"}))
    with pytest.raises(Refused, match="type the new number again"):
        await run_command(_job("u-adm", {"company": "702", "state": "enabled"}))
    with pytest.raises(Refused, match="type the new number again"):
        await run_command(_job("u-adm", {"company": "702", "state": "enabled", "confirm": "701"}))
    assert {c: r.state for c, r in (await _rows(LIVE)).items()} == {"701": "enabled",
                                                                   "702": "not_configured"}
    outcome = await run_command(_job("u-adm", {"company": "702", "state": "enabled",
                                               "confirm": "702"}))
    assert outcome.text == "Live company changed from 701 to 702"
    assert {c: r.state for c, r in (await _rows(LIVE)).items()} == {"701": "disabled",
                                                                   "702": "enabled"}
    assert ("companies.live_company_changed",
            "u-adm: Live company changed from 701 to 702") in await _audit()


# ==================================================== 5. refusals

async def test_only_an_admin_decides_and_only_for_the_own_or_a_linked_space():
    await _discover_all()
    with pytest.raises(Refused, match="only an Admin"):
        await run_command(_job("u-ops", {"company": "701", "state": "enabled"}))
    with pytest.raises(Refused, match="is not a test space of"):
        await run_command(_job("u-adm", {"space": OTHER, "company": "999", "state": "enabled"}))
    with pytest.raises(Refused, match="has not been seen"):
        await run_command(_job("u-adm", {"company": "555", "state": "enabled"}))
    with pytest.raises(Refused, match="enabled or disabled"):
        await run_command(_job("u-adm", {"company": "701", "state": "live"}))
    assert {r.state for r in (await _rows(LIVE)).values()} == {"not_configured"}
    assert await _audit() == []


async def test_a_person_of_another_space_cannot_reach_this_one():
    # the sender has no record in the test space, and the job names it as its own space
    await _discover_all()
    with pytest.raises(Refused, match="no active access record"):
        await run_command(_job("u-adm", {"company": "802", "state": "enabled"}, space=TEST))


# ==================================================== 6. the link

@pytest.mark.parametrize("space, test_of, problem", [
    (TEST, LIVE, None),
    (OTHER, LIVE, None),
    (LIVE, TEST, "only a test space"),
    (TEST, OTHER, "must be a live space"),
    (TEST, TEST, "must be a live space"),
    (TEST, "test_c278_missing", "unknown log space"),
])
async def test_only_a_permanent_test_space_links_to_a_permanent_live_space(space, test_of, problem):
    async with async_session() as db:
        if problem is None:
            await companies.validate_link(db, space, test_of)
        else:
            with pytest.raises(ValueError, match=problem):
                await companies.validate_link(db, space, test_of)


# ==================================================== 7. the mirror

async def test_the_admins_row_follows_a_change_and_the_sweep_discovers():
    mirror = InMemoryMirrorWriter()
    # the sweep discovers and writes the row of each live space that has a Teams binding; here
    # it is told which
    written = await companies.sweep_once(mirror, only=[LIVE], now=NOW)
    assert written == {LIVE: 1}
    pk, sk = KEY_LAYOUT["companies"].key(LIVE)
    row = json.loads(mirror.items[(pk, sk)].payload_json)
    assert [c["company"] for c in row["companies"]] == ["701"]
    assert [c["company"] for c in row["test_spaces"][0]["companies"]] == ["802", "803"]
    await companies.run(_job("u-adm", {"company": "701", "state": "enabled"}), mirror=mirror, now=NOW)
    row = json.loads(mirror.items[(pk, sk)].payload_json)
    assert row["live_company"] == "701"


# ==================================================== 8. the link, through the customers API

async def test_an_operator_links_and_unlinks_a_test_space_through_the_customers_api():
    from httpx import ASGITransport, AsyncClient

    from app.main import app

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
        # the unlinked test space is linked to the live one
        linked = await client.patch(f"/api/v1/customers/{OTHER}", json={"test_of": LIVE})
        assert linked.status_code == 200 and linked.json()["test_of"] == LIVE
        # a live space cannot be anyone's test space, and a test space cannot hold another
        refused = await client.patch(f"/api/v1/customers/{LIVE}", json={"test_of": TEST})
        assert refused.status_code == 400 and "only a test space" in refused.json()["detail"]
        wrong = await client.patch(f"/api/v1/customers/{OTHER}", json={"test_of": TEST})
        assert wrong.status_code == 400 and "must be a live space" in wrong.json()["detail"]
        assert (await client.get(f"/api/v1/customers/{OTHER}")).json()["test_of"] == LIVE
        # an empty string removes the link; other fields of the space are untouched
        cleared = await client.patch(f"/api/v1/customers/{OTHER}", json={"test_of": ""})
        assert cleared.status_code == 200 and cleared.json()["test_of"] is None
        assert cleared.json()["environment"] == "test"
    await _discover_all()
    async with async_session() as db:
        view = await companies.overview(db, LIVE, now=NOW)
    assert [t["code"] for t in view["test_spaces"]] == [TEST]
