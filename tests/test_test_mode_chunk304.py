"""Chunk 304 (eSmart Eye v2, step 90): Test mode on the backend.

An Admin of a live data space can look at a company of its linked test space instead of live data.
The choice is theirs alone, stays until they go back to live (owner, 5 Dec 2026), and is held here,
never decided by the page. While someone is in Test, the test company's pages are built under the
test space's own keys, their questions read only the test space, and what would act on data
(watches, routines, issue actions, delivery checks) is refused. Made-up spaces and companies.

Pinned here
-----------
    who        only an Admin, only a company enabled in the linked test space; one audit line each
    the row    the person's choice is mirrored as USER#<id>#TESTMODE, {} once they are back
    the scope  a question by someone in Test reads the test space and the chosen company only;
               a routine run of theirs does not, and nobody else's is touched
    companies  a test space may have several enabled companies; a scope names the one it reads
    pages      built only for companies someone is in Test on, only under company keys of the
               test space, and never under a key a live row uses
    writes     refused in Test with one plain sentence; preferences and Admin work go on
    answers    labelled "Test · 802" and kept in the history; the agent's memory never mixes them
"""

import asyncio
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
from app.persistence.models.teams_conversation_turn import TeamsConversationTurn
from app.persistence.models.teams_test_mode import TeamsTestMode
from app.persistence.models.tenant_company import ENABLED, NOT_CONFIGURED, TenantCompany
from app.persistence.repositories.site_repository import SiteRepository
from app.services import access, scoped_data
from app.services.access.people import users
from app.services.teams import history
from app.services.teams.command_outcome import Refused
from app.services.teams.commands import run_command
from app.services.teams.contracts import AnswerPayload, Command, QuestionJob
from app.services.teams.memory import ConversationMemory
from app.services.teams.mirror import InMemoryMirrorWriter
from app.services.test_mode import commands as test_commands
from app.services.test_mode import pages as test_pages
from app.services.test_mode import store as test_store
from app.settings import settings
from tests.teams_fakes import StubQuestionSteps

LIVE, TEST = "test_c304_live", "test_c304_test"
NOW = datetime.now(timezone.utc).replace(microsecond=0)


async def _wipe() -> None:
    async with async_session() as s:
        for model in (TeamsTestMode, TeamsConversationTurn, LogTransaction, Job, TenantCompany, AuditEvent):
            await s.execute(delete(model).where(model.customer_code.in_((LIVE, TEST))))
        for space in (LIVE, TEST):
            for site in ("AAA", "BBB", "CCC"):
                await SiteRepository(s).remove(space, site)
        await s.execute(delete(Customer).where(Customer.customer_code == TEST))
        await s.execute(delete(Customer).where(Customer.customer_code == LIVE))
        await s.commit()


@pytest.fixture(autouse=True)
async def spaces():
    """A live space (company 701, site AAA) and its linked test space (802 and 803 enabled, 804 not
    configured; site AAA standing for 802/AAA and 803/AAA, site BBB for 802/BBB); an Admin and an
    Ops manager of the live space; Supervisors of site AAA, of BBB (a test site of 802 only) and of
    CCC (a live site the test space has not) (chunk 314); calls at AAA in both spaces."""
    await _wipe()
    async with async_session() as db:
        db.add(Customer(customer_code=LIVE, display_name="Live Co", kind=LogSpaceKind.permanent,
                        environment=LogSpaceEnvironment.live))
        await db.flush()
        db.add(Customer(customer_code=TEST, display_name="Test Co", kind=LogSpaceKind.permanent,
                        environment=LogSpaceEnvironment.test, test_of=LIVE))
        await db.flush()
        for space, company, state in ((LIVE, "701", ENABLED), (TEST, "802", ENABLED), (TEST, "803", ENABLED),
                                      (TEST, "804", NOT_CONFIGURED)):
            db.add(TenantCompany(customer_code=space, company=company, state=state, first_seen_at=NOW,
                                 last_seen_at=NOW))
        repo = SiteRepository(db)
        await repo.upsert(LIVE, "AAA", "Alpha", sort_order=0)
        await repo.set_places(LIVE, "AAA", [("701", "AAA")], actor="test")
        await repo.upsert(LIVE, "BBB", "Beta", sort_order=1)
        await repo.upsert(LIVE, "CCC", "Gamma", sort_order=2)
        await repo.upsert(TEST, "AAA", "Alpha test", sort_order=0)
        await repo.set_places(TEST, "AAA", [("802", "AAA"), ("803", "AAA")], actor="test")
        await repo.upsert(TEST, "BBB", "Beta test", sort_order=1)
        await repo.set_places(TEST, "BBB", [("802", "BBB")], actor="test")
        for object_id, role in (("u-adm", "admin"), ("u-ops", "ops_manager")):
            await users.create_user(
                db, LIVE, object_id, actor=users.Actor.system("superadmin"), now=NOW,
                change=users.UserChange(display_name=object_id, role_code=role, all_sites=True))
        for object_id, site in (("u-sup", "AAA"), ("u-sup-b", "BBB"), ("u-sup-c", "CCC")):
            await users.create_user(
                db, LIVE, object_id, actor=users.Actor.system("superadmin"), now=NOW,
                change=users.UserChange(display_name=object_id, role_code="supervisor", all_sites=False,
                                        site_ids=(site,)))
        job = Job(customer_code=TEST, filename="t.log", document_type="transaction_log",
                  storage_key=f"{TEST}/{uuid.uuid4().hex}/t.log", status="completed")
        db.add(job)
        await db.flush()
        for company, qty in (("802", 8), ("803", 3)):
            for i in range(qty):
                at = NOW - timedelta(hours=1, minutes=i)
                db.add(LogTransaction(customer_code=TEST, job_id=job.id, sealed=True, started_at=at, ended_at=at,
                                      date=at.date(), method="ConfirmPickLine", company=company, warehouse="AAA",
                                      status=LogTransactionStatus.success))
        await db.commit()
    yield
    await _wipe()


def _job(sender: str, kind: str, payload: dict | None = None, site_id: str | None = None) -> QuestionJob:
    return QuestionJob(job_id=f"j-{uuid.uuid4()}", tenant_id="t", customer_code=LIVE, conversation_id="c",
                       sender_object_id=sender, sender_name=sender, question=f"admin: {kind}", source="tab",
                       site_id=site_id, command=Command(kind=kind, by=sender, payload=payload or {}))


async def _switch(company: str = "802", sender: str = "u-adm", mirror=None, site_id: str | None = None):
    outcome = await test_commands.run(_job(sender, "test_mode_set", {"company": company}, site_id=site_id),
                                      mirror=mirror or InMemoryMirrorWriter())
    # chunk 308: what the consumer does once the answer is posted (the rest of the pages)
    for follow_up in outcome.after_answer:
        await follow_up()
    return outcome


@pytest.fixture(autouse=True)
async def _no_build_left_over():
    """Chunk 307: each test starts with no page build running and nothing remembered as built."""
    await test_pages.wait_for_builds()
    test_pages.forget_builds()
    yield
    await test_pages.wait_for_builds()
    test_pages.forget_builds()


def _row(mirror: InMemoryMirrorWriter, sk: str) -> dict | None:
    env = mirror.items.get((f"EYE#{LIVE}", sk))
    return json.loads(env.payload_json) if env else None


# ==================================================== 1. who may switch, and the row


async def test_an_admin_switches_to_an_enabled_test_company_and_the_row_says_so():
    mirror = InMemoryMirrorWriter()
    outcome = await _switch("802", mirror=mirror)
    assert "802" in str(outcome)
    async with async_session() as db:
        row = await test_store.current(db, LIVE, "u-adm")
        company = (await db.execute(select(TenantCompany).where(
            TenantCompany.customer_code == TEST, TenantCompany.company == "802"))).scalar_one()
        audit = (await db.execute(select(AuditEvent).where(AuditEvent.customer_code == LIVE))).scalars().all()
    assert (row.test_space, row.company) == (TEST, "802")
    assert company.last_tested_at is not None
    assert [a.action for a in audit if a.action.startswith("test_mode.")] == ["test_mode.started"]
    mirrored = _row(mirror, "USER#u-adm#TESTMODE")
    assert (mirrored["space"], mirrored["company"], mirrored["label"]) == (TEST, "802", "Test · 802")


async def test_going_back_to_live_clears_the_row_and_the_mirror():
    await _switch("802")
    mirror = InMemoryMirrorWriter()
    await test_commands.run(_job("u-adm", "test_mode_clear"), mirror=mirror)
    async with async_session() as db:
        assert await test_store.current(db, LIVE, "u-adm") is None
    assert _row(mirror, "USER#u-adm#TESTMODE") == {}


async def test_switching_company_while_in_test_moves_the_one_row():
    await _switch("802")
    await _switch("803")
    async with async_session() as db:
        rows = (await db.execute(select(TeamsTestMode).where(TeamsTestMode.customer_code == LIVE))).scalars().all()
    assert [(r.user_object_id, r.company) for r in rows] == [("u-adm", "803")]


@pytest.mark.parametrize("sender,company,why", [
    ("u-ops", "802", "Supervisor"),       # an Ops manager is neither an Admin nor a Supervisor
    ("u-adm", "804", "not enabled"),      # in the test space, not configured
    ("u-adm", "701", "not enabled"),      # the live company is not a test company
    ("u-adm", "9x9", "not enabled"),      # never seen anywhere
])
async def test_a_switch_is_refused_for_other_roles_and_any_company_not_enabled(sender, company, why):
    with pytest.raises(Refused, match=why):
        await _switch(company, sender=sender)
    async with async_session() as db:
        assert await test_store.current(db, LIVE, sender) is None


async def test_a_supervisor_switches_to_an_enabled_test_company():
    mirror = InMemoryMirrorWriter()
    outcome = await _switch("802", sender="u-sup", mirror=mirror)
    assert "802" in str(outcome)
    async with async_session() as db:
        row = await test_store.current(db, LIVE, "u-sup")
    assert (row.test_space, row.company) == (TEST, "802")
    assert _row(mirror, "USER#u-sup#TESTMODE")["label"] == "Test · 802"


def test_only_admins_and_supervisors_may_switch():
    def record(role: str, status: str = "active") -> access.AccessRecord:
        return access.AccessRecord(LIVE, "u", "U", role, role, status, False, ("AAA",))

    assert [test_store.may_switch(record(role)) for role in ("admin", "supervisor", "ops_manager", "picker")] == [
        True, True, False, False]
    assert not test_store.may_switch(record("supervisor", "deactivated"))
    assert not test_store.may_switch(None)


# ==================================================== 2. the scope


async def test_a_test_space_with_two_enabled_companies_reads_the_one_the_scope_names():
    async with async_session() as db:
        named = await scoped_data.sites_scope(db, TEST, all_sites=True, site_ids=(), company="803")
        unnamed = await scoped_data.sites_scope(db, TEST, all_sites=True, site_ids=())
        not_enabled = await scoped_data.sites_scope(db, TEST, all_sites=True, site_ids=(), company="804")
    assert (named.company, named.closed_reason) == ("803", "")
    # without a name the old rule holds: two enabled companies and none chosen read nothing
    assert unnamed.closed_reason == scoped_data.SEVERAL_COMPANIES
    assert not_enabled.closed_reason


async def test_the_live_space_still_reads_its_one_company():
    async with async_session() as db:
        live = await scoped_data.sites_scope(db, LIVE, all_sites=True, site_ids=())
    assert (live.customer_code, live.company, live.closed_reason) == (LIVE, "701", "")


async def test_a_question_by_someone_in_test_reads_the_test_company_only():
    await _switch("803")
    from app import teams_question_steps

    ask = QuestionJob(job_id="j-ask", tenant_id="t", customer_code=LIVE, conversation_id="c",
                      sender_object_id="u-adm", sender_name="u-adm", question="how many picks?", source="tab")
    _, scope = await teams_question_steps.asker(ask)
    assert (scope.customer_code, scope.company, scope.all_sites) == (TEST, "803", True)
    async with scoped_data.open_session(async_session, scope) as db:
        companies = set((await db.execute(select(LogTransaction.company))).scalars().all())
    assert companies == {"803"}


async def test_a_supervisors_question_in_test_reads_their_own_sites_only():
    await _switch("802", sender="u-sup")
    from app import teams_question_steps

    ask = QuestionJob(job_id="j-sup", tenant_id="t", customer_code=LIVE, conversation_id="c",
                      sender_object_id="u-sup", sender_name="u-sup", question="how many picks?", source="tab")
    _, scope = await teams_question_steps.asker(ask)
    # site BBB is 802's too, but the Supervisor has only AAA, so only 802/AAA is read
    assert (scope.customer_code, scope.company, scope.all_sites, scope.site_ids) == (TEST, "802", False, ("AAA",))
    assert [(p.company, p.warehouse) for p in scope.site_places] == [("802", "AAA")]
    assert scope.closed_reason == ""


@pytest.mark.parametrize("sender,company", [
    ("u-sup-c", "802"),   # CCC is a live site the test space has not
    ("u-sup-b", "803"),   # BBB is a test site, but of 802 only
])
async def test_a_supervisor_with_no_site_in_the_test_company_reads_nothing(sender, company):
    # owner, 7 Dec 2026: "if no authorized site matches, show no data", never every site instead
    await _switch(company, sender=sender)
    async with async_session() as db:
        record = await access.access_record_for(db, LIVE, sender)
        scope = await test_store.scope_for(db, record, LIVE)
    assert (scope.customer_code, scope.all_sites, scope.site_ids) == (TEST, False, ())
    assert scope.closed_reason == test_store.NO_SITE_IN_COMPANY


async def test_a_supervisor_of_a_test_site_of_the_company_still_reads_it():
    await _switch("802", sender="u-sup-b")
    async with async_session() as db:
        record = await access.access_record_for(db, LIVE, "u-sup-b")
        scope = await test_store.scope_for(db, record, LIVE)
    assert (scope.site_ids, scope.closed_reason) == (("BBB",), "")


async def test_an_admins_question_in_test_still_reads_every_site():
    await _switch("802")
    async with async_session() as db:
        record = await access.access_record_for(db, LIVE, "u-adm")
        scope = await test_store.scope_for(db, record, LIVE)
    assert (scope.customer_code, scope.company, scope.all_sites, scope.closed_reason) == (TEST, "802", True, "")


async def test_a_routine_run_and_another_person_stay_on_live():
    await _switch("802")
    from app import teams_question_steps

    routine = QuestionJob(job_id="task-7-1764072000", tenant_id="t", customer_code=LIVE, conversation_id="c",
                          sender_object_id="u-adm", sender_name="u-adm", question="picks?", source="tab")
    other = QuestionJob(job_id="j-2", tenant_id="t", customer_code=LIVE, conversation_id="c",
                        sender_object_id="u-ops", sender_name="u-ops", question="picks?", source="tab")
    assert (await teams_question_steps.asker(routine))[1].customer_code == LIVE
    assert (await teams_question_steps.asker(other))[1].customer_code == LIVE


async def test_a_test_company_disabled_after_the_switch_reads_nothing():
    await _switch("802")
    async with async_session() as db:
        company = (await db.execute(select(TenantCompany).where(
            TenantCompany.customer_code == TEST, TenantCompany.company == "802"))).scalar_one()
        company.state = "disabled"
        await db.commit()
        record = await access.access_record_for(db, LIVE, "u-adm")
        scope = await test_store.scope_for(db, record, LIVE)
    assert scope.customer_code == TEST and scope.closed_reason


# ==================================================== 3. the pages


async def test_pages_are_built_only_for_the_test_company_under_the_test_spaces_company_keys():
    mirror = InMemoryMirrorWriter()
    assert await test_pages.sweep_once(mirror) == []
    await _switch("802")
    await test_pages.wait_for_builds()
    test_pages.forget_builds()       # as if the last build were older than the sweep's 5 minutes
    assert await test_pages.sweep_once(mirror) == [(TEST, "802")]
    keys = sorted(sk for pk, sk in mirror.items)
    assert {pk for pk, _ in mirror.items} == {f"EYE#{TEST}"}
    # Overview needs the analytics of the space, which this fixture does not plant; the server's
    # test space has them, so its Overview row is written there like every other
    for wanted in ("CO#802#SITE#all#CHECKS", "CO#802#SITE#AAA#CHECKS", "CO#802#SITE#BBB#CHECKS",
                   "CO#802#SITE#all#RELEASES", "CO#802#SITE#AAA#RELEASES", "CO#802#SITE#all#SITES", "SITES",
                   # chunk 371: the Scanners page, under the test company's key like every other page
                   "CO#802#SITE#all#SCANNERS", "CO#802#SITE#AAA#SCANNERS", "CO#802#SITE#BBB#SCANNERS"):
        assert wanted in keys, wanted
    assert not [k for k in keys if "#803#" in k]
    # never the key without a company: two test companies would overwrite each other there
    assert not [k for k in keys if k.startswith("SITE#")]
    sites = json.loads(mirror.items[(f"EYE#{TEST}", "SITES")].payload_json)
    assert [s["site_id"] for s in sites["sites"]] == ["AAA", "BBB"]


async def test_a_test_site_with_a_drawn_floor_gets_its_floor_rows(monkeypatch):
    # chunk 426: only the site the setting names; the same site of the live space has its own entry
    mirror, floors = InMemoryMirrorWriter(), {TEST: {"AAA"}, LIVE: {"BBB"}}
    await _switch("802")
    await test_pages.wait_for_builds()
    assert await test_pages.sweep_floors(mirror, floors=floors) == [(TEST, "802", "AAA")]
    floor_rows = lambda: sorted(sk.removeprefix("CO#802#SITE#AAA#") for _pk, sk in mirror.items if "#FLOOR" in sk)  # noqa: E731
    # the five rows of tonight and last night and, since chunk 430, the list of the kept nights
    assert floor_rows() == ["FLOOR", "FLOORDELIVERIES", "FLOORLASTNIGHT", "FLOORLASTORDERS", "FLOORORDERS", "FLOORTONIGHT"]
    # chunk 430: the nights before last night are kept for a test company too, two rows each, by their own sweep
    monkeypatch.setattr(test_pages.floor_nights, "_MEMORIES", {})
    assert await test_pages.sweep_floor_nights(mirror, floors=floors) == [(TEST, "802", "AAA")]
    nights = [name for name in floor_rows() if "#" in name]
    assert len(nights) == 2 * (settings.teams_floor_earlier_nights - 1)
    assert {name.split("#")[0] for name in nights} == {"FLOORNIGHT", "FLOORORDERS"}

    # a floor that cannot be read is reported and holds back nothing else
    async def broken(*_args, **_kwargs):
        raise RuntimeError("the read failed")

    monkeypatch.setattr(test_pages.floor_page, "compute", broken)
    assert await test_pages.sweep_floors(mirror, floors=floors) == []
    test_pages.forget_builds()
    assert await test_pages.sweep_once(mirror) == [(TEST, "802")]


# ==================================================== 4. writes, and answers


@pytest.mark.parametrize("kind,payload", [
    ("watch_add", {"kind": "delivery", "target": "D-1"}),
    ("task_create", {"title": "x"}),
    ("advisory_act", {"advisory_id": "a-1", "action": "acknowledge"}),
])
async def test_what_acts_on_data_is_refused_in_test(kind, payload):
    await _switch("802")
    with pytest.raises(Refused, match="test data"):
        await run_command(_job("u-adm", kind, payload))


async def test_preferences_go_on_in_test():
    await _switch("802")
    outcome = await run_command(_job("u-adm", "preference_set", {"area": "app", "settings": {"view": "simple"}}))
    assert "test data" not in str(outcome)


async def test_a_test_answer_is_kept_with_its_label_and_never_feeds_a_live_question():
    async with async_session() as db:
        memory = ConversationMemory(db, max_turns=10)
        live_job = QuestionJob(job_id="j-live", tenant_id="t", customer_code=LIVE, conversation_id="conv",
                               sender_object_id="u-adm", sender_name="u-adm", question="live q", source="tab")
        test_job = live_job.model_copy(update={"job_id": "j-test", "question": "test q"})
        await memory.record("conv", LIVE, question="live q", answer="live a", job_id="j-live",
                            details=history.details_from(live_job, AnswerPayload(job_id="j-live", conversation_id="conv",
                                                                                 answer="live a")))
        await memory.record("conv", LIVE, question="test q", answer="test a", job_id="j-test",
                            details=history.details_from(test_job, AnswerPayload(
                                job_id="j-test", conversation_id="conv", answer="test a", test_label="Test · 802")))
        await db.commit()
        as_live = [t["content"] for t in await memory.history("conv", LIVE)]
        as_test = [t["content"] for t in await memory.history("conv", LIVE, test_label="Test · 802")]
        stored = (await db.execute(select(TeamsConversationTurn.test_label).where(
            TeamsConversationTurn.job_id == "j-test", TeamsConversationTurn.role == "assistant"))).scalar_one()
    assert as_live == ["live q", "live a"]
    assert as_test == ["test q", "test a"]
    assert stored == "Test · 802"


# ==================================================== 5. a check only passes when its agent looked


def test_an_agents_check_is_no_data_when_the_agent_has_not_looked_lately():
    from app.services.checks import registry

    facts = dict(issues=(), has_counts=True, lines_today=120, lines_week=900, deliveries_today=12, fill_rate=0.991,
                 fill_target=0.98, unsealed_share=0.05, calls_last_day=400, share_limit=0.20)
    looked = {c["id"]: c for c in registry.judge_all(registry.Facts(**facts, agents_ran=frozenset({"stock", "location",
                                                                                                    "delivery"})))}
    nobody = {c["id"]: c for c in registry.judge_all(registry.Facts(**facts, agents_ran=frozenset()))}
    assert looked["counts_match"]["status"] == "passing"
    # test data no agent has looked at, or an agent switched off: never "All counts match"
    assert (nobody["counts_match"]["status"], nobody["counts_match"]["result"]) == ("no_data", "Not checked lately")
    assert nobody["leave_complete"]["status"] == "no_data"
    # a figure needs no agent
    assert nobody["picked_in_full"]["status"] == "passing"


def test_an_open_issue_still_fails_its_check_when_the_agent_has_not_looked_lately():
    from app.services.checks import registry

    high = registry.IssueFact(id="i", kind="count_gap", severity="high", status="open", title="x", snoozed_until=None)
    facts = registry.Facts(issues=(high,), has_counts=True, lines_today=1, lines_week=1, deliveries_today=1,
                           fill_rate=0.99, fill_target=0.98, unsealed_share=0.0, calls_last_day=1, share_limit=0.2,
                           agents_ran=frozenset())
    assert {c["id"]: c for c in registry.judge_all(facts)}["counts_match"]["status"] == "failing"


async def test_the_companies_row_says_when_each_test_company_was_last_used():
    from app.services.access.tenancy import companies

    await _switch("802")
    async with async_session() as db:
        view = await companies.overview(db, LIVE)
    tested = {c["company"]: c["last_tested_at"] for c in view["test_spaces"][0]["companies"]}
    assert tested["802"] is not None and tested["803"] is None


async def test_a_switch_answers_with_the_landing_pages_and_builds_the_rest_right_after():
    # chunk 307: the switch used to wait for all 13 pages (about 30 s live); now it answers with the
    # site list and the page the person lands on, and the rest follows without holding the answer
    mirror = InMemoryMirrorWriter()
    await _switch("802", mirror=mirror, site_id="AAA")
    keys = {sk for pk, sk in mirror.items if pk == f"EYE#{TEST}"}
    assert {"CO#802#SITE#AAA#CHECKS", "SITES"} <= keys
    assert not {"CO#802#SITE#BBB#CHECKS", "CO#802#SITE#all#RELEASES", "CO#802#SITE#all#SITES"} & keys
    await test_pages.wait_for_builds()
    keys = {sk for pk, sk in mirror.items if pk == f"EYE#{TEST}"}
    assert {"CO#802#SITE#all#CHECKS", "CO#802#SITE#BBB#CHECKS", "CO#802#SITE#all#RELEASES",
            "CO#802#SITE#AAA#RELEASES", "CO#802#SITE#all#SITES"} <= keys


async def test_a_switch_from_a_site_the_test_company_has_not_lands_on_all_sites():
    mirror = InMemoryMirrorWriter()
    await _switch("802", mirror=mirror, site_id="ZZZ")
    keys = {sk for pk, sk in mirror.items if pk == f"EYE#{TEST}"}
    assert "CO#802#SITE#all#CHECKS" in keys and "CO#802#SITE#AAA#CHECKS" not in keys


@pytest.mark.parametrize("from_site", ["ZZZ", None])
async def test_a_supervisor_lands_on_their_own_site_never_on_all_sites(from_site):
    mirror = InMemoryMirrorWriter()
    await _switch("802", sender="u-sup", mirror=mirror, site_id=from_site)
    keys = {sk for pk, sk in mirror.items if pk == f"EYE#{TEST}"}
    assert {"CO#802#SITE#AAA#CHECKS", "SITES"} <= keys
    assert "CO#802#SITE#all#CHECKS" not in keys


async def test_a_supervisor_with_no_site_in_the_test_company_lands_on_no_page():
    mirror = InMemoryMirrorWriter()
    await _switch("802", sender="u-sup-c", mirror=mirror, site_id="CCC")
    keys = {sk for pk, sk in mirror.items if pk == f"EYE#{TEST}"}
    # only the site list, which the edge cuts down to none of theirs, so the page shows its empty state
    assert keys == {"SITES"}
    assert _row(mirror, "USER#u-sup-c#TESTMODE")["company"] == "802"


async def test_the_sweep_never_builds_a_company_a_switch_is_building_or_built_in_the_last_5_minutes():
    mirror = InMemoryMirrorWriter()
    await _switch("802", mirror=mirror)
    # the rest of the switch's build is still under way: the sweep leaves the company alone
    assert await test_pages.sweep_once(mirror) == []
    await test_pages.wait_for_builds()
    # built a moment ago: still left alone
    assert await test_pages.sweep_once(mirror) == []
    test_pages.forget_builds()
    assert await test_pages.sweep_once(mirror) == [(TEST, "802")]


async def test_a_failed_rest_of_the_build_lets_the_sweep_try_again(monkeypatch):
    mirror = InMemoryMirrorWriter()

    async def broken(*args, **kwargs):
        raise RuntimeError("database went away")
    monkeypatch.setattr(test_pages, "_build", broken)
    await _switch("802", mirror=mirror)
    await test_pages.wait_for_builds()
    monkeypatch.undo()
    assert await test_pages.sweep_once(mirror) == [(TEST, "802")]


async def test_a_failed_landing_build_does_not_keep_the_company_from_the_sweep(monkeypatch):
    mirror = InMemoryMirrorWriter()

    async def broken(*args, **kwargs):
        raise RuntimeError("database went away")
    monkeypatch.setattr(test_pages.site_checks, "compute", broken)
    outcome = await _switch("802", mirror=mirror)
    assert "802" in outcome.text          # the switch itself is saved and answered
    monkeypatch.undo()
    await test_pages.wait_for_builds()
    assert await test_pages.sweep_once(mirror) == [(TEST, "802")]


# ==================================================== chunk 308: rapid switches, end to end
# Live, 6 Dec 2026: switching 940 -> 920 -> Live took up to 15 s, because each switch left the last
# company's background build running beside the next switch. These go through the real consumer and
# command router, as a tab's switch does; 802 stands for 940 and 803 for 920.


class _Sqs:
    def __init__(self):
        self.deleted: list[str] = []

    def delete_message(self, **kwargs):
        self.deleted.append(kwargs["ReceiptHandle"])

    def change_message_visibility(self, **kwargs):
        pass


class _Poster:
    """Every answer posted, with the background builds running at the moment it was posted."""

    def __init__(self):
        self.posted: list[tuple[str, list]] = []

    async def post(self, payload):
        self.posted.append((payload.answer, sorted(test_pages.running_builds())))


class _Gate:
    """Holds every background build at its first Pick releases page until opened, as a slow live build."""

    def __init__(self, monkeypatch):
        self.opened = asyncio.Event()
        original = test_pages.releases_detail.compute

        async def held(*args, **kwargs):
            await self.opened.wait()
            return await original(*args, **kwargs)
        monkeypatch.setattr(test_pages.releases_detail, "compute", held)

    async def open_and_finish(self):
        self.opened.set()
        await test_pages.wait_for_builds()


@pytest.fixture
def gate(monkeypatch):
    """A `_Gate` that always opens at the end, so a failed test never leaves a build waiting forever."""
    held = _Gate(monkeypatch)
    yield held
    held.opened.set()


@pytest.fixture
def tab(monkeypatch):
    """A consumer wired as live (real command router), its pages going to one in-memory mirror."""
    from app.services.teams.commands import run_command
    from app.services.teams.consumer import TeamsQuestionConsumer
    from app.teams_question_steps import TeamsQuestionHandler

    mirror, poster = InMemoryMirrorWriter(), _Poster()
    monkeypatch.setattr(test_commands, "build_mirror_writer_from_settings", lambda: mirror)

    async def bound(_tenant):
        return LIVE
    steps = StubQuestionSteps(resolve_customer=bound, run_command=run_command)
    consumer = TeamsQuestionConsumer(sqs=_Sqs(), queue_url="q", poster=poster, concurrency=1, visibility_seconds=60,
                                     ledger=steps.ledger, question_handler=TeamsQuestionHandler())

    async def send(sender: str, kind: str, company: str | None = None, site_id: str | None = "AAA"):
        job = _job(sender, kind, {"company": company} if company else None, site_id=site_id)
        with steps.applied():
            await consumer.process_message({"ReceiptHandle": job.job_id, "Body": job.model_dump_json()})
    return type("Tab", (), {"send": staticmethod(send), "mirror": mirror, "poster": poster})


async def _second_admin() -> None:
    async with async_session() as db:
        await users.create_user(db, LIVE, "u-adm2", actor=users.Actor.system("superadmin"), now=NOW,
                                change=users.UserChange(display_name="u-adm2", role_code="admin", all_sites=True))
        await db.commit()


def _test_keys(mirror: InMemoryMirrorWriter) -> set[str]:
    return {sk for pk, sk in mirror.items if pk == f"EYE#{TEST}"}


async def test_a_rapid_switch_802_803_live_stops_the_builds_nobody_looks_at_any_more(tab, gate):
    await tab.send("u-adm", "test_mode_set", "802")
    await tab.send("u-adm", "test_mode_set", "803")
    await tab.send("u-adm", "test_mode_clear")
    assert [text for text, _ in tab.poster.posted] == [
        "Now showing test data for company 802", "Now showing test data for company 803", "Back on live data"]
    # each switch answered with its landing pages
    assert {"CO#802#SITE#AAA#CHECKS", "CO#803#SITE#AAA#CHECKS", "SITES"} <= _test_keys(tab.mirror)
    # nobody looks at 802 or 803 any more: neither background build goes on to write its pages
    await gate.open_and_finish()
    assert not {"CO#802#SITE#all#RELEASES", "CO#803#SITE#all#RELEASES"} & _test_keys(tab.mirror)
    assert test_pages.running_builds() == set()
    # and a stopped build is never taken for a finished one
    assert not test_pages.is_fresh(test_store.TestView(TEST, "802"))
    assert not test_pages.is_fresh(test_store.TestView(TEST, "803"))


async def test_leaving_a_company_another_admin_still_looks_at_keeps_its_build(tab, gate):
    await _second_admin()
    await tab.send("u-adm2", "test_mode_set", "802")
    await tab.send("u-adm", "test_mode_set", "802")
    await tab.send("u-adm", "test_mode_set", "803")
    await tab.send("u-adm", "test_mode_clear")
    # u-adm2 is still on 802: its build goes on; nobody is on 803 any more: that one stops
    assert test_pages.running_builds() == {(TEST, "802")}
    await gate.open_and_finish()
    assert {"CO#802#SITE#all#RELEASES", "CO#802#SITE#BBB#CHECKS"} <= _test_keys(tab.mirror)
    assert "CO#803#SITE#all#RELEASES" not in _test_keys(tab.mirror)
    assert test_pages.is_fresh(test_store.TestView(TEST, "802"))
    assert not test_pages.is_fresh(test_store.TestView(TEST, "803"))


async def test_two_admins_switching_to_one_company_share_one_build(tab, gate):
    await _second_admin()
    await tab.send("u-adm", "test_mode_set", "802")
    await tab.send("u-adm2", "test_mode_set", "802")
    assert test_pages.running_builds() == {(TEST, "802")}
    assert len([t for t in test_pages._rest_tasks.values() if not t.done()]) == 1
    await gate.open_and_finish()
    assert test_pages.is_fresh(test_store.TestView(TEST, "802"))


async def test_coming_back_to_a_stopped_company_builds_it_again_in_full(tab, gate):
    await tab.send("u-adm", "test_mode_set", "802")
    await tab.send("u-adm", "test_mode_set", "803")
    await tab.send("u-adm", "test_mode_set", "802")
    assert test_pages.running_builds() == {(TEST, "802")}
    await gate.open_and_finish()
    assert {"CO#802#SITE#all#RELEASES", "CO#802#SITE#BBB#CHECKS", "CO#802#SITE#all#SITES"} <= _test_keys(tab.mirror)
    assert test_pages.is_fresh(test_store.TestView(TEST, "802"))
    assert not test_pages.is_fresh(test_store.TestView(TEST, "803"))


async def test_the_answer_is_posted_before_the_background_build_starts(tab, gate):
    await tab.send("u-adm", "test_mode_set", "802")
    assert tab.poster.posted == [("Now showing test data for company 802", [])]
    assert test_pages.running_builds() == {(TEST, "802")}
    await gate.open_and_finish()


async def test_a_stopped_build_leaves_the_company_to_the_sweep_for_whoever_is_still_on_it(tab, gate):
    await tab.send("u-adm", "test_mode_set", "802")
    # an Admin's row moved by hand (a second tab, say) is still on 802 after the build is stopped
    test_pages.cancel_build(test_store.TestView(TEST, "802"))
    await gate.open_and_finish()
    assert not test_pages.is_fresh(test_store.TestView(TEST, "802"))
    test_pages.forget_builds()       # the landing claim too, as after it runs out
    assert await test_pages.sweep_once(tab.mirror) == [(TEST, "802")]


async def test_a_landing_claim_that_never_gets_its_build_runs_out(monkeypatch):
    view = test_store.TestView(TEST, "802")
    now = [1000.0]
    monkeypatch.setattr(test_pages, "_clock", lambda: now[0])
    await test_pages.build_landing(view, InMemoryMirrorWriter(), site_id="AAA")
    assert test_pages.is_fresh(view)          # the sweep leaves it to the switch for now
    now[0] += test_pages.CLAIM_SECONDS + 1
    assert not test_pages.is_fresh(view)      # a switch that never started its build does not block it


async def test_each_switch_logs_how_long_each_step_took(tab, caplog):
    import logging
    caplog.set_level(logging.INFO, logger="app.services.test_mode.commands")
    await tab.send("u-adm", "test_mode_set", "802")
    await tab.send("u-adm", "test_mode_set", "803")
    lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith("test_mode.switched")]
    assert len(lines) == 2
    assert "company=802" in lines[0] and "landing_ms=" in lines[0] and "mirror_ms=" in lines[0]
    assert "stopped=802" in lines[1]
    await test_pages.wait_for_builds()


async def test_a_test_company_whose_drill_downs_fail_still_gets_every_stock_page_and_no_stale_drill_downs(monkeypatch):
    # fifth review, 16 Dec 2026: the stock page was marked as having drill-downs before they were
    # built, and a failure there skipped the sites after it and the site list
    from app.services.teams import stock_extra

    await _switch("802")
    await test_pages.wait_for_builds()
    stock_extra.forget_writes()  # this test's store starts empty, so the memory of writes does too
    mirror = InMemoryMirrorWriter()
    view = test_store.TestView(TEST, "802")
    await test_pages.build_view(view, mirror)
    stock_keys = sorted(sk for _pk, sk in mirror.items if sk.endswith("#STOCK"))
    drill = lambda store, sk: json.loads(store.items[(f"EYE#{TEST}", sk + "EXTRA")].payload_json)  # noqa: E731
    assert len(stock_keys) >= 2 and all(drill(mirror, sk)["available"] is True for sk in stock_keys)

    async def broken(*_args, **_kwargs):
        raise RuntimeError("the drill-down read failed")

    monkeypatch.setattr(stock_extra, "compute", broken)
    again = InMemoryMirrorWriter()
    again.items.update(mirror.items)  # the rows of the build before are still in the store
    await test_pages.build_view(view, again)
    assert sorted(sk for _pk, sk in again.items if sk.endswith("#STOCK")) == stock_keys  # no site was skipped
    assert all(drill(again, sk)["available"] is False for sk in stock_keys)  # the old ones are not left as current
    assert any(sk == "SITES" for _pk, sk in again.items)  # and the build went on to its end


async def test_a_test_companys_stalled_drill_down_holds_back_no_page_and_not_the_site_list(monkeypatch):
    import asyncio

    from app.services.teams import stock_extra

    events: list[str] = []

    class Recording(InMemoryMirrorWriter):
        async def put(self, envelope):
            events.append(envelope.sk)
            return await super().put(envelope)

    async def stalled(*_args, **_kwargs):
        events.append("drill-down starts")
        await asyncio.sleep(3600)

    await _switch("802")
    await test_pages.wait_for_builds()
    monkeypatch.setattr(stock_extra, "compute", stalled)
    monkeypatch.setattr(stock_extra, "EXTRA_SECONDS", 0.05)
    await asyncio.wait_for(test_pages.build_view(test_store.TestView(TEST, "802"), Recording()), timeout=20)
    first_drill_down = events.index("drill-down starts")
    pages = [at for at, event in enumerate(events) if event.endswith("#STOCK")]
    assert len(pages) >= 2 and max(pages) < first_drill_down
    assert events.index("SITES") < first_drill_down


async def test_the_minute_sweep_builds_no_drill_down_so_one_test_company_cannot_delay_another(monkeypatch):
    # sixth review, 16 Dec 2026: the minute sweep built each test company's drill-downs before the
    # next company's pages, inside the loop that also writes Overview. They have a pass of their own.
    from app.services.teams import stock_extra

    started: list[str] = []

    async def stalled(*_args, **_kwargs):
        started.append("drill-down")
        await asyncio.sleep(3600)

    await _switch("802")
    await test_pages.wait_for_builds()
    test_pages.forget_builds()
    monkeypatch.setattr(stock_extra, "compute", stalled)
    monkeypatch.setattr(stock_extra, "EXTRA_SECONDS", 0.05)
    mirror = InMemoryMirrorWriter()
    assert await asyncio.wait_for(test_pages.sweep_once(mirror), timeout=20) == [(TEST, "802")]
    assert started == [] and not any(sk.endswith("#STOCKEXTRA") for _pk, sk in mirror.items)
    assert any(sk.endswith("#STOCK") for _pk, sk in mirror.items)
    # their own pass writes them: here the row that says a stalled one is not available
    assert await asyncio.wait_for(test_pages.sweep_extras(mirror), timeout=20) == [(TEST, "802")]
    rows = [json.loads(env.payload_json) for (_pk, sk), env in mirror.items.items() if sk.endswith("#STOCKEXTRA")]
    assert len(rows) >= 2 and all(r["available"] is False and r["fresh_for_seconds"] == stock_extra.FRESH_SECONDS
                                  for r in rows)


async def test_drill_downs_a_switch_marked_unavailable_come_back_at_the_next_scheduled_pass(monkeypatch):
    # seventh review, 16 Dec 2026: the switch's build and the scheduled pass write the same row,
    # but only the scheduled pass remembered what it wrote. After a switch stored "not available",
    # the pass saw the same figures as its own last write and skipped them for 30 minutes.
    from app.services.teams import stock_extra

    await _switch("802")
    await test_pages.wait_for_builds()
    stock_extra.forget_writes()  # this test's store starts empty, so the memory of writes does too
    mirror = InMemoryMirrorWriter()
    view = test_store.TestView(TEST, "802")
    state = lambda: {json.loads(env.payload_json)["available"]  # noqa: E731
                     for (_pk, sk), env in mirror.items.items() if sk.endswith("#STOCKEXTRA")}
    # 1. the scheduled pass writes healthy drill-downs
    assert await test_pages.sweep_extras(mirror) == [(TEST, "802")]
    assert state() == {True}
    # 2. a switch's build fails to read them and stores the row that says so
    real = stock_extra.compute

    async def broken(*_args, **_kwargs):
        raise RuntimeError("the drill-down read failed")

    monkeypatch.setattr(stock_extra, "compute", broken)
    test_pages.forget_builds()
    await test_pages.start_rest(view, mirror, landed_on="all")
    assert state() == {False}
    # 3. the read works again: the very next scheduled pass brings them back, same figures or not
    monkeypatch.setattr(stock_extra, "compute", real)
    assert await test_pages.sweep_extras(mirror) == [(TEST, "802")]
    assert state() == {True}


async def test_a_write_that_lands_after_its_build_was_stopped_is_still_replaced_by_the_next_pass(monkeypatch):
    # eighth review, 16 Dec 2026: the store's write runs in a thread, so stopping a build in the
    # middle of one does not stop the write. The row landed, the memory of writes never heard of
    # it, and the next pass skipped recovered figures equal to what it remembered.
    from app.services.teams import stock_extra

    class LandsThenHangs(InMemoryMirrorWriter):
        is_hanging = False

        async def put(self, envelope):
            stored = await super().put(envelope)
            if self.is_hanging and envelope.sk.endswith("#STOCKEXTRA"):
                await asyncio.sleep(3600)  # the row is in the store; the caller never hears back
            return stored

    await _switch("802")
    await test_pages.wait_for_builds()
    stock_extra.forget_writes()  # this test's store starts empty, so the memory of writes does too
    mirror = LandsThenHangs()
    view = test_store.TestView(TEST, "802")
    state = lambda: {json.loads(env.payload_json)["available"]  # noqa: E731
                     for (_pk, sk), env in mirror.items.items() if sk.endswith("#STOCKEXTRA")}
    # 1. the scheduled pass writes healthy drill-downs
    assert await test_pages.sweep_extras(mirror) == [(TEST, "802")]
    assert state() == {True}
    # 2. a switch's build cannot read them; its "not available" row lands, and the build is stopped
    real = stock_extra.compute

    async def broken(*_args, **_kwargs):
        raise RuntimeError("the drill-down read failed")

    monkeypatch.setattr(stock_extra, "compute", broken)
    test_pages.forget_builds()
    mirror.is_hanging = True
    task = test_pages.start_rest(view, mirror, landed_on="all")
    for _ in range(400):
        if False in state():
            break
        await asyncio.sleep(0.01)
    assert False in state()
    assert test_pages.cancel_build(view) is True
    await asyncio.gather(task, return_exceptions=True)
    # 3. the read works again: the next scheduled pass replaces every row the stopped build left
    mirror.is_hanging = False
    monkeypatch.setattr(stock_extra, "compute", real)
    assert await test_pages.sweep_extras(mirror) == [(TEST, "802")]
    assert state() == {True}


class HoldsWrites(InMemoryMirrorWriter):
    """A store whose drill-down writes, while held, land only when released: as a thread
    would, they go on although the caller was stopped."""

    def __init__(self):
        super().__init__()
        self.is_holding, self.release, self.landing, self.answers = False, asyncio.Event(), [], []

    async def _land(self, envelope):
        await self.release.wait()
        self.answers.append(await InMemoryMirrorWriter.put(self, envelope))

    async def put(self, envelope):
        if self.is_holding and envelope.sk.endswith("#STOCKEXTRA"):
            self.landing.append(asyncio.ensure_future(self._land(envelope)))
            return await asyncio.shield(self.landing[-1])
        return await super().put(envelope)


async def test_a_stopped_builds_write_that_lands_late_cannot_replace_a_newer_healthy_refresh(monkeypatch):
    # ninth review, 16 Dec 2026: the store's write runs in a thread, so the write of a stopped
    # build can land after the next pass has stored good figures, and it replaced them.
    # Each drill-down row now carries the time its build started, and the store keeps the newer.
    from app.services.teams import stock_extra

    await _switch("802")
    await test_pages.wait_for_builds()
    stock_extra.forget_writes()  # this test's store starts empty, so the memory of writes does too
    mirror = HoldsWrites()
    view = test_store.TestView(TEST, "802")
    state = lambda: {json.loads(env.payload_json)["available"]  # noqa: E731
                     for (_pk, sk), env in mirror.items.items() if sk.endswith("#STOCKEXTRA")}
    # 1. the scheduled pass writes healthy drill-downs
    assert await test_pages.sweep_extras(mirror) == [(TEST, "802")]
    assert state() == {True}
    # 2. a switch's build cannot read them; its "not available" write is on its way when it is stopped
    real = stock_extra.compute

    async def broken(*_args, **_kwargs):
        raise RuntimeError("the drill-down read failed")

    monkeypatch.setattr(stock_extra, "compute", broken)
    test_pages.forget_builds()
    mirror.is_holding = True
    task = test_pages.start_rest(view, mirror, landed_on="all")
    for _ in range(400):
        if mirror.landing:
            break
        await asyncio.sleep(0.01)
    assert len(mirror.landing) == 1 and state() == {True}  # under way, not landed
    assert test_pages.cancel_build(view) is True
    await asyncio.gather(task, return_exceptions=True)
    # 3. the read works again and the healthy pass saves first
    mirror.is_holding = False
    monkeypatch.setattr(stock_extra, "compute", real)
    await asyncio.sleep(0.01)
    assert await test_pages.sweep_extras(mirror) == [(TEST, "802")]
    assert state() == {True}
    # 4. only now does the stopped build's write land: the store refuses it, the tabs stay
    mirror.release.set()
    await asyncio.gather(*mirror.landing)
    assert mirror.answers == [False] and state() == {True}


def _drill_down_states(mirror) -> set:
    return {json.loads(env.payload_json)["available"]
            for (_pk, sk), env in mirror.items.items() if sk.endswith("#STOCKEXTRA")}


async def _broken(*_args, **_kwargs):
    raise RuntimeError("the drill-down read failed")


async def test_two_builds_that_start_in_the_same_instant_are_still_told_apart(monkeypatch):
    # tenth review, 16 Dec 2026: the stamp was the clock in milliseconds, so two builds started
    # in one millisecond carried the same stamp, and the store takes a row over an equal one.
    from app.services.teams import stock_extra

    instant = datetime(2026, 12, 16, 10, 0, tzinfo=timezone.utc)

    class Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            return instant

    await _switch("802")
    await test_pages.wait_for_builds()
    stock_extra.forget_writes()  # this test's store starts empty, so the memory of writes does too
    monkeypatch.setattr(stock_extra, "datetime", Frozen)  # every build below starts at 10:00:00.000
    mirror, view, real = HoldsWrites(), test_store.TestView(TEST, "802"), stock_extra.compute
    assert await test_pages.sweep_extras(mirror) == [(TEST, "802")]
    # the older build fails; its "not available" write is on its way when the build is stopped
    monkeypatch.setattr(stock_extra, "compute", _broken)
    test_pages.forget_builds()
    mirror.is_holding = True
    task = test_pages.start_rest(view, mirror, landed_on="all")
    for _ in range(400):
        if mirror.landing:
            break
        await asyncio.sleep(0.01)
    assert len(mirror.landing) == 1
    test_pages.cancel_build(view)
    await asyncio.gather(task, return_exceptions=True)
    # the newer build, started in the same instant, saves healthy figures first
    mirror.is_holding = False
    monkeypatch.setattr(stock_extra, "compute", real)
    assert await test_pages.sweep_extras(mirror) == [(TEST, "802")]
    assert _drill_down_states(mirror) == {True}
    # the older write lands only now, and is refused
    mirror.release.set()
    await asyncio.gather(*mirror.landing)
    assert mirror.answers == [False] and _drill_down_states(mirror) == {True}


async def test_an_older_build_that_fails_late_cannot_hide_a_newer_unchanged_refresh(monkeypatch):
    # tenth review: the newer build found the same figures as the store holds and wrote nothing,
    # so its stamp never reached the store, and an older build that failed afterwards stored
    # its "not available" row over the healthy one.
    from app.services.teams import stock_extra

    await _switch("802")
    await test_pages.wait_for_builds()
    stock_extra.forget_writes()  # this test's store starts empty, so the memory of writes does too
    mirror, view, real = InMemoryMirrorWriter(), test_store.TestView(TEST, "802"), stock_extra.compute
    assert await test_pages.sweep_extras(mirror) == [(TEST, "802")]
    # the older build starts and is still reading
    reading, let_it_fail = asyncio.Event(), asyncio.Event()

    async def slow_then_broken(*_args, **_kwargs):
        reading.set()
        await let_it_fail.wait()
        raise RuntimeError("the drill-down read failed")

    monkeypatch.setattr(stock_extra, "compute", slow_then_broken)
    test_pages.forget_builds()
    task = test_pages.start_rest(view, mirror, landed_on="all")
    await asyncio.wait_for(reading.wait(), timeout=20)
    writes_before = mirror.put_count  # its pages are out; its drill-down read is under way
    # the newer build starts after it, finds the same figures and writes nothing
    monkeypatch.setattr(stock_extra, "compute", real)
    assert await test_pages.sweep_extras(mirror) == [(TEST, "802")]
    assert mirror.put_count == writes_before and _drill_down_states(mirror) == {True}
    # only now does the older build fail: its "not available" row must not be stored
    let_it_fail.set()
    await asyncio.gather(task, return_exceptions=True)
    assert _drill_down_states(mirror) == {True}
