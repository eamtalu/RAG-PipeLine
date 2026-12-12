"""Chunk 319: the earlier turns Ask shows the model follow the selected site, as its data does.

Chunk 317 made Ask read only the site selected in the context bar. The edge keeps one
conversation per (space, company), so after switching from London to Brighton the London turns
were still replayed to the model, which could quote London's figures under Brighton. The history
a question is given now sits inside the same narrowed scope as its data. Made-up spaces and sites.

Pinned here (end to end through the consumer, with the real history loader)
-----------------------------------------------------------------------------
    site        a question on BRI after a LON turn is given the BRI turns only
    all sites   a question on All sites is given the turns of every site the person may see,
                and the turns asked on All sites
    access      a turn from a site the person has since lost is dropped
    closed      a scope that reads nothing is given no history
    test mode   Test turns are still kept apart from Live turns by their label
"""

import uuid
from datetime import datetime, timezone

import pytest
from sqlalchemy import delete

from app.config.database import async_session
from app.persistence.models.access import AuditEvent
from app.persistence.models.customer import Customer, LogSpaceEnvironment, LogSpaceKind
from app.persistence.models.teams_conversation_turn import TeamsConversationTurn
from app.persistence.models.teams_test_mode import TeamsTestMode
from app.persistence.models.tenant_company import ENABLED, TenantCompany
from app.persistence.repositories.site_repository import SiteRepository
from app.persistence.repositories.teams_repository import ExchangeDetails
from app.services import scoped_data
from app.services.access.people import users
from app.services.teams import consumer as c
from app.services.teams.contracts import Command, QuestionJob
from app.services.teams.memory import ConversationMemory
from app.services.teams.mirror import InMemoryMirrorWriter
from app.services.test_mode import commands as test_commands
from tests.teams_fakes import StubQuestionSteps

LIVE, TEST = "test_c319_live", "test_c319_test"
CONV = "conv-c319"
NOW = datetime.now(timezone.utc).replace(microsecond=0)
SITES = ("BRI", "LON")
SUPER = users.Actor.system("superadmin")


async def _wipe() -> None:
    async with async_session() as s:
        for model in (TeamsTestMode, TenantCompany, AuditEvent, TeamsConversationTurn):
            await s.execute(delete(model).where(model.customer_code.in_((LIVE, TEST))))
        for space in (LIVE, TEST):
            for site in SITES:
                await SiteRepository(s).remove(space, site)
        await s.execute(delete(Customer).where(Customer.customer_code == TEST))
        await s.execute(delete(Customer).where(Customer.customer_code == LIVE))
        await s.commit()


@pytest.fixture(autouse=True)
async def spaces():
    """A live space (company 701; BRI = 701/BRI, LON = 701/LON) and its test space (company 940;
    the same two sites); an Admin, a Supervisor of BRI, and a Supervisor of BRI and LON."""
    await _wipe()
    async with async_session() as db:
        db.add(Customer(customer_code=LIVE, display_name="Live Co", kind=LogSpaceKind.permanent,
                        environment=LogSpaceEnvironment.live))
        await db.flush()
        db.add(Customer(customer_code=TEST, display_name="Test Co", kind=LogSpaceKind.permanent,
                        environment=LogSpaceEnvironment.test, test_of=LIVE))
        await db.flush()
        for space, company in ((LIVE, "701"), (TEST, "940")):
            db.add(TenantCompany(customer_code=space, company=company, state=ENABLED, first_seen_at=NOW,
                                 last_seen_at=NOW))
        repo = SiteRepository(db)
        for space, company in ((LIVE, "701"), (TEST, "940")):
            for order, site in enumerate(SITES):
                await repo.upsert(space, site, site, sort_order=order)
                await repo.set_places(space, site, [(company, site)], actor="test")
        await users.create_user(db, LIVE, "u-adm", actor=SUPER, now=NOW,
                                change=users.UserChange(display_name="u-adm", role_code="admin", all_sites=True))
        for object_id, sites in (("u-sup", ("BRI",)), ("u-sup-two", ("BRI", "LON"))):
            await users.create_user(db, LIVE, object_id, actor=SUPER, now=NOW,
                                    change=users.UserChange(display_name=object_id, role_code="supervisor",
                                                            all_sites=False, site_ids=sites))
        await db.commit()
    yield
    await _wipe()


async def _turn(sender: str, site_id: str | None, question: str, answer: str, *, test_label: str | None = None) -> None:
    """One earlier exchange of the conversation, stored as the consumer stores it."""
    async with async_session() as db:
        await ConversationMemory(db, max_turns=20).record(
            CONV, LIVE, question=question, answer=answer, job_id=f"j-{uuid.uuid4()}",
            details=ExchangeDetails(sender_object_id=sender, site_id=site_id, blocks=[], asked_at=NOW,
                                    answered_at=NOW, data_as_of=None, provisional=False, test_label=test_label))


def _question(sender: str, site_id: str | None) -> QuestionJob:
    return QuestionJob(job_id=f"j-{uuid.uuid4()}", tenant_id="t", customer_code=LIVE, conversation_id=CONV,
                       sender_object_id=sender, sender_name=sender, question="and how many are late?",
                       source="tab", site_id=site_id)


async def _history_given(job: QuestionJob) -> list[str]:
    """What the model is handed as earlier turns when the consumer answers the job."""
    from app import teams_question_steps

    seen: list[list[dict]] = []

    async def run_agent(job, history, progress=None):
        seen.append(history)
        return {"answer": "ok"}

    async def record(job, payload):
        return None

    async def resolve(tenant_id):
        return LIVE

    consumer = c.TeamsQuestionConsumer(
        sqs=None, queue_url="q", poster=None, concurrency=1, visibility_seconds=30, wait_seconds=0,
        steps=StubQuestionSteps(run_agent=run_agent, load_history=teams_question_steps.load_history,
                                record_exchange=record, resolve_customer=resolve,
                                view_of_test_data=teams_question_steps.view_of_test_data))
    payload = await consumer._answer(job)
    assert payload.status == "ok", payload.answer
    return [turn["content"] for turn in seen[0]]


async def _switch_to_test(sender: str) -> None:
    job = QuestionJob(job_id=f"j-{uuid.uuid4()}", tenant_id="t", customer_code=LIVE, conversation_id="c",
                      sender_object_id=sender, sender_name=sender, question="admin: test_mode_set",
                      source="tab", command=Command(kind="test_mode_set", by=sender, payload={"company": "940"}))
    outcome = await test_commands.run(job, mirror=InMemoryMirrorWriter())
    for follow_up in outcome.after_answer:
        await follow_up()


# ==================================================== 1. the selected site


async def test_a_brighton_question_after_a_london_turn_is_given_no_london_turn():
    await _turn("u-adm", "LON", "picks open at London?", "London has 40 open")
    await _turn("u-adm", "BRI", "picks open at Brighton?", "Brighton has 12 open")
    await _turn("u-adm", "all", "picks open everywhere?", "52 open across sites")
    assert await _history_given(_question("u-adm", "BRI")) == ["picks open at Brighton?", "Brighton has 12 open"]


# ==================================================== 2. All sites


@pytest.mark.parametrize("site_id", ["all", None])
async def test_all_sites_is_given_every_visible_sites_turns_and_the_all_sites_turns(site_id):
    await _turn("u-sup-two", "LON", "picks open at London?", "London has 40 open")
    await _turn("u-sup-two", "BRI", "picks open at Brighton?", "Brighton has 12 open")
    await _turn("u-sup-two", "all", "picks open everywhere?", "52 open across sites")
    assert await _history_given(_question("u-sup-two", site_id)) == [
        "picks open at London?", "London has 40 open", "picks open at Brighton?", "Brighton has 12 open",
        "picks open everywhere?", "52 open across sites"]


# ==================================================== 3. access changed since


async def test_a_turn_from_a_site_the_person_lost_is_dropped():
    await _turn("u-sup-two", "LON", "picks open at London?", "London has 40 open")
    await _turn("u-sup-two", "BRI", "picks open at Brighton?", "Brighton has 12 open")
    async with async_session() as db:
        await users.update_user(db, LIVE, "u-sup-two", actor=SUPER, now=NOW, change=users.UserChange(site_ids=("BRI",)))
        await db.commit()
    assert await _history_given(_question("u-sup-two", "all")) == ["picks open at Brighton?", "Brighton has 12 open"]


# ==================================================== 4. a closed scope


async def test_a_scope_that_reads_nothing_is_given_no_history():
    await _turn("u-sup", "BRI", "picks open at Brighton?", "Brighton has 12 open")
    await _turn("u-sup", "LON", "picks open at London?", "London has 40 open")
    assert await _history_given(_question("u-sup", "LON")) == []


# ==================================================== 5. Test mode


async def test_test_mode_turns_are_kept_apart_by_label_and_by_site():
    from app import teams_question_steps

    await _switch_to_test("u-adm")
    label = (await teams_question_steps.view_of_test_data(_question("u-adm", "BRI")))[1]
    await _turn("u-adm", "BRI", "live picks at Brighton?", "live 12")
    await _turn("u-adm", "LON", "test picks at London?", "test 4", test_label=label)
    await _turn("u-adm", "BRI", "test picks at Brighton?", "test 3", test_label=label)
    assert await _history_given(_question("u-adm", "BRI")) == ["test picks at Brighton?", "test 3"]


# ==================================================== 6. the rule beside the scope


def test_the_history_rule_follows_the_narrowed_scope():
    within = scoped_data.history_within
    selected = within(scoped_data.DataScope("c", site_ids=("BRI",), selected_site="BRI"))
    assert (selected.covers("BRI"), selected.covers("LON"), selected.covers("all"), selected.covers(None)) == (
        True, False, False, False)
    named = within(scoped_data.DataScope("c", site_ids=("BRI", "LON")))
    assert (named.covers("BRI"), named.covers("BIC"), named.covers("all"), named.covers(None)) == (True, False, True, True)
    every = within(scoped_data.DataScope("c", all_sites=True))
    assert every.covers("BIC") and every.covers("all")
    closed = within(scoped_data.DataScope("c", all_sites=True, closed_reason="no company is enabled"))
    assert closed.is_empty and not closed.covers("BRI") and not closed.covers(None)
