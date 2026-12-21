"""Chunk 381: the Postgres subject store - `agent_focus_subjects`.

One row per run that read data inside a conversation. Reading back rechecks today's access:
only subjects of sites the person's data scope may see now. Rows go with the conversation
history's retention, with a tenant purge and with a person's deletion.
"""

from datetime import datetime, timedelta, timezone

from sqlalchemy import delete, select

from app.config.database import async_session
from app.persistence.models.agent_focus_subject import AgentFocusSubject
from app.persistence.models.customer import Customer
from app.services.agent_subjects.store import PostgresSubjectStore
from app.services.logspace_cleanup import purge_logspace
from app.services.scoped_data import DataScope

CC = "subjects381"
NOW = datetime(2026, 12, 21, 10, 0, tzinfo=timezone.utc)


def _row(n: int, *, site="BRI", minutes_ago=0, conversation="conv-1", partition="", cc=CC,
         user="user-1") -> dict:
    return {"tenant": cc, "conversation_id": conversation, "partition": partition,
            "user_id": user, "request_id": f"req-{cc}-{n}", "subject_id": f"s{n}", "site_id": site,
            "asked_at": NOW - timedelta(minutes=minutes_ago),
            "fields": {"tools": "at_risk_vans", "route": str(n)},
            "sources": {"route": "user_words"}, "provenance": "user_words"}


async def _wipe(cc: str = CC):
    async with async_session() as db:
        await db.execute(delete(AgentFocusSubject).where(AgentFocusSubject.customer_code == cc))
        await db.commit()


async def _count(cc: str = CC) -> int:
    async with async_session() as db:
        return len((await db.execute(
            select(AgentFocusSubject.id).where(AgentFocusSubject.customer_code == cc))).all())


async def _recent(store, scope, **over):
    query = {"tenant": CC, "conversation_id": "conv-1", "partition": "", "data_scope": scope,
             "limit": 10, **over}
    return [row["subject_id"] for row in await store.recent(**query)]


EVERY_SITE = DataScope.for_system(CC)
BRIGHTON = DataScope(CC, site_ids=("BRI", "LON"), selected_site="BRI")
LONDON = DataScope(CC, site_ids=("BRI", "LON"), selected_site="LON")
BOTH = DataScope(CC, site_ids=("BRI", "LON"))          # All sites, holding Brighton and London
LONDON_ONLY = DataScope(CC, site_ids=("LON",))         # All sites, after Brighton was lost
CLOSED = DataScope(CC, all_sites=True, closed_reason="no company is enabled")


async def _save(store, row: dict, scope=EVERY_SITE):
    await store.save(row, data_scope=scope)


async def test_a_saved_subject_comes_back_as_the_same_row_newest_first():
    await _wipe()
    store = PostgresSubjectStore(async_session)
    await _save(store, _row(1, minutes_ago=10))
    await _save(store, _row(2, minutes_ago=1))
    rows = await store.recent(tenant=CC, conversation_id="conv-1", partition="",
                              data_scope=EVERY_SITE, limit=10)
    assert [row["subject_id"] for row in rows] == ["s2", "s1"]
    assert rows[0] == _row(2, minutes_ago=1)
    await _wipe()


async def test_the_same_request_saved_twice_is_one_subject():
    await _wipe()
    store = PostgresSubjectStore(async_session)
    await _save(store, _row(1))
    await _save(store, _row(1))
    assert await _count() == 1
    await _wipe()


async def test_only_this_conversation_this_tenant_and_this_part_of_the_memory_is_read():
    await _wipe()
    store = PostgresSubjectStore(async_session)
    await _save(store, _row(1))
    await _save(store, _row(2, conversation="conv-2"))
    await _save(store, _row(3, partition="test:demo"))
    assert await _recent(store, EVERY_SITE) == ["s1"]
    assert await _recent(store, EVERY_SITE, partition="test:demo") == ["s3"]
    assert await _recent(store, EVERY_SITE, tenant="another-tenant") == []
    await _wipe()


async def test_the_sites_a_subject_covers_are_the_sites_the_run_could_read():
    await _wipe()
    store = PostgresSubjectStore(async_session)
    await _save(store, _row(1), BRIGHTON)
    await _save(store, _row(2), BOTH)
    await _save(store, _row(3), EVERY_SITE)
    async with async_session() as db:
        saved = {s.subject_id: (s.covered_sites, s.covers_every_site) for s in (await db.execute(
            select(AgentFocusSubject).where(AgentFocusSubject.customer_code == CC))).scalars()}
    assert saved == {"s1": (["BRI"], False), "s2": (["BRI", "LON"], False), "s3": ([], True)}
    await _wipe()


async def test_a_run_with_no_scope_or_a_closed_one_saves_nothing():
    await _wipe()
    store = PostgresSubjectStore(async_session)
    await _save(store, _row(1), None)
    await _save(store, _row(2), CLOSED)
    assert await _count() == 0


async def test_all_sites_is_a_view_and_a_subject_is_recalled_only_when_every_site_it_covers_is_held():
    """Monday: a supervisor holding Brighton and London asks on All sites, and on London.
    Tuesday: Brighton is lost. The mixed subject must not come back; the London one may."""
    await _wipe()
    store = PostgresSubjectStore(async_session)
    await _save(store, _row(1, site="all", minutes_ago=3), BOTH)       # covers BRI and LON
    await _save(store, _row(2, site="LON", minutes_ago=2), LONDON)     # covers LON only
    await _save(store, _row(3, site="BRI", minutes_ago=1), BRIGHTON)   # covers BRI only
    assert await _recent(store, BOTH) == ["s3", "s2", "s1"]            # Monday, All sites
    assert await _recent(store, LONDON_ONLY) == ["s2"]                 # Tuesday, All sites
    assert await _recent(store, LONDON) == ["s2"]                      # London selected
    assert await _recent(store, BRIGHTON) == ["s3"]                    # Brighton selected
    assert await _recent(store, CLOSED) == [] and await _recent(store, None) == []
    await _wipe()


async def test_a_subject_read_on_every_site_comes_back_only_to_someone_who_reads_every_site():
    await _wipe()
    store = PostgresSubjectStore(async_session)
    await _save(store, _row(1), EVERY_SITE)
    assert await _recent(store, EVERY_SITE) == ["s1"]
    assert await _recent(store, BOTH) == [] and await _recent(store, LONDON) == []
    await _wipe()


async def test_the_same_site_of_another_company_is_another_subject_space():
    """The enabled company changes while the site id stays the same: the old company's
    subject must not come back, although every site it covers is still held."""
    await _wipe()
    store = PostgresSubjectStore(async_session)
    in_701 = DataScope(CC, site_ids=("BRI",), selected_site="BRI", company="701")
    in_702 = DataScope(CC, site_ids=("BRI",), selected_site="BRI", company="702")
    no_company = DataScope(CC, site_ids=("BRI",), selected_site="BRI")
    await _save(store, _row(1, minutes_ago=2), in_701)
    await _save(store, _row(2, minutes_ago=1), no_company)
    assert await _recent(store, in_701) == ["s1"]
    assert await _recent(store, in_702) == []
    assert await _recent(store, no_company) == ["s2"]
    # an All sites view of the other company does not recall it either
    assert await _recent(store, DataScope(CC, all_sites=True, company="702")) == []
    await _wipe()


async def test_a_subject_read_in_another_data_space_is_never_recalled():
    """A person in Test reads the test space; its subjects are not the live space's."""
    await _wipe()
    store = PostgresSubjectStore(async_session)
    live = DataScope(CC, site_ids=("BRI",), selected_site="BRI")
    test_space = DataScope(f"{CC}-test", site_ids=("BRI",), selected_site="BRI")
    await _save(store, _row(1), test_space)
    assert await _recent(store, live) == [] and await _recent(store, test_space) == ["s1"]
    await _wipe()


async def test_the_limit_counts_the_subjects_the_person_may_see():
    await _wipe()
    store = PostgresSubjectStore(async_session)
    for n in range(1, 7):
        await _save(store, _row(n, minutes_ago=n), BRIGHTON if n % 2 else LONDON)
    assert await _recent(store, LONDON, limit=2) == ["s2", "s4"]
    await _wipe()


async def test_old_subjects_go_with_the_history_retention():
    await _wipe()
    store = PostgresSubjectStore(async_session)
    await _save(store, {**_row(1), "asked_at": NOW - timedelta(days=31)})
    await _save(store, {**_row(2), "asked_at": NOW - timedelta(days=29)})
    assert await store.purge_once(now=NOW, retention_days=30) == 1
    assert await store.purge_once(now=NOW, retention_days=30) == 0
    assert await _count() == 1
    await _wipe()


async def test_a_tenant_purge_deletes_its_subjects():
    cc = "subjectspurge381"
    async with async_session() as db:
        await db.execute(delete(AgentFocusSubject).where(AgentFocusSubject.customer_code == cc))
        await db.execute(delete(Customer).where(Customer.customer_code == cc))
        db.add(Customer(customer_code=cc, name="subject probe", timezone="Europe/London"))
        await db.commit()
    await _save(PostgresSubjectStore(async_session), _row(1, cc=cc))
    assert await _count(cc) == 1
    async with async_session() as db:
        assert await purge_logspace(db, cc)
        await db.commit()
    assert await _count(cc) == 0


def test_the_teams_channel_has_one_subject_store():
    # the web channel has no conversation id yet, so it keeps no subjects and needs no store
    from app import teams_question_steps

    assert isinstance(teams_question_steps.SUBJECTS, PostgresSubjectStore)
