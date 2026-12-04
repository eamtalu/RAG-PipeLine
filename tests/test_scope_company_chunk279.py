"""Chunk 279 (v2 phase 2, stage 2b): the scope carries the enabled company of its data space.

Until now the company limited a read only for a person limited to sites. A person with every
site read every row of the data space, whatever its company. From this chunk a scope built for a
person names one company, the enabled one, and every table that carries a company is read by it.
No company number is special: the fixtures use numbers on purpose different from the real ones.

Pinned here
-----------
    company     every site, one company: only that company's rows, never another's or none's
    sites       a site's pairs of another company are not read; a site without pairs reads its
                warehouse under the scope's company only
    no company  rows that name no company (old advisories, server checks, sign-ins) are not
                read through a company scope
    sign-ins    one exception, until sign-ins get a company (stage 2c): a person with every site
                in a space that has only ever shown one company keeps their sign-in count, and
                only where a tool asks for it by name
    closed      a space with no enabled company, or more than one, is read by nobody
    spaces      the same company number in two data spaces stays two things
    as before   a scope without a company (a system caller) reads as it did
"""
import uuid
from datetime import datetime, timezone

import pytest
from sqlalchemy import delete, select

from app.config.database import async_session
from app.persistence.models.advisory import Advisory
from app.persistence.models.analytics_fact import AnalyticsFact
from app.persistence.models.customer import Customer
from app.persistence.models.job import Job
from app.persistence.models.log_entry import LogEntry
from app.persistence.models.log_transaction import LogTransaction, LogTransactionStatus
from app.persistence.models.tenant_company import DISABLED, ENABLED, NOT_CONFIGURED, TenantCompany
from app.services import scoped_data
from app.services.access import AccessRecord
from app.services.scoped_data import DataScope, Place

CC, OTHER = "test_c279_a", "test_c279_b"
AT = datetime(2026, 9, 10, 9, 0, tzinfo=timezone.utc)


def _record(*sites: str, all_sites: bool = False, cc: str = CC) -> AccessRecord:
    return AccessRecord(cc, "u-1", "Sam", "supervisor", "Supervisor", "active", all_sites,
                        tuple(sites), {"ask": "allowed"})


def _sql(model, scope: DataScope) -> str:
    rule = scoped_data.registry.BY_TABLE[model.__tablename__]
    return str(rule.condition(scope).compile(compile_kwargs={"literal_binds": True}))


# --- the rule, as SQL -------------------------------------------------------------------------

def test_every_site_within_a_company_reads_that_company_only():
    sql = _sql(AnalyticsFact, DataScope(CC, all_sites=True, company="701"))
    assert "analytics_facts.company = '701'" in sql and "IS NULL" not in sql


def test_a_scope_without_a_company_reads_as_before():
    sql = _sql(AnalyticsFact, DataScope.for_system(CC))
    assert "company" not in sql


def test_a_site_pair_of_another_company_is_not_read():
    scope = DataScope(CC, site_ids=("S",), company="701",
                      places=(Place("701", "AAA"), Place("702", "AAA"), Place("702", "BBB")))
    sql = _sql(AnalyticsFact, scope)
    assert "'701'" in sql and "'702'" not in sql and "'BBB'" not in sql


def test_a_site_whose_pairs_are_all_of_another_company_reads_nothing():
    scope = DataScope(CC, site_ids=("S",), company="701", places=(Place("702", "AAA"),))
    assert _sql(AnalyticsFact, scope) == "false"


def test_a_closed_scope_reads_no_operational_row():
    scope = DataScope(CC, all_sites=True, closed_reason="no company is enabled")
    assert _sql(AnalyticsFact, scope) == "false" and _sql(LogEntry, scope) == "false"
    assert "no company is enabled" in scope.note


def test_log_lines_follow_their_transaction_into_the_company():
    sql = _sql(LogEntry, DataScope(CC, all_sites=True, company="701"))
    assert "owner_txn.company = '701'" in sql


# --- the rule, on rows -------------------------------------------------------------------------

async def _plant(db) -> None:
    """Calls and facts under two companies and under none, in one space, plus the first
    company's number again in another space."""
    db.add_all([Customer(customer_code=CC), Customer(customer_code=OTHER)])
    await db.flush()
    jobs = {cc: Job(customer_code=cc, filename="c279.log", document_type="transaction_log",
                    storage_key=f"{cc}/{uuid.uuid4().hex}/c279.log", status="completed")
            for cc in (CC, OTHER)}
    db.add_all(jobs.values())
    await db.flush()

    def call(cc, tag, company, warehouse, user, method="Pick"):
        return LogTransaction(customer_code=cc, job_id=jobs[cc].id, reqid=tag, method=method,
                              company=company, warehouse=warehouse, user_name=user, started_at=AT,
                              ended_at=AT, date=AT.date(), status=LogTransactionStatus.success)
    db.add_all([
        call(CC, "t-701", "701", "AAA", "UA"), call(CC, "t-702", "702", "AAA", "UB"),
        call(CC, "t-signin", None, None, "UA", method="CheckOperator"),
        call(CC, "t-token", None, None, "UA", method="GetAccessToken"),
        call(CC, "t-server", None, None, None, method="CheckServer"),
        call(OTHER, "t-other-701", "701", "AAA", "UZ"),
    ])
    for item, cc, company in (("f-701", CC, "701"), ("f-702", CC, "702"), ("f-none", CC, None),
                              ("f-other-701", OTHER, "701")):
        db.add(AnalyticsFact(customer_code=cc, source_transaction_id=uuid.uuid4(),
                             source_started_at=AT, event_time=AT, source_version_hash="h" * 64,
                             item_number=item, company=company, warehouse="AAA"))
    for key, company in (("a-701", "701"), ("a-702", "702"), ("a-none", None)):
        db.add(Advisory(customer_code=CC, site_id="AAA", company=company, agent="stock",
                        dedup_key=key, severity="high", title=key, status="open"))
    await db.flush()


async def _calls(db) -> set[str]:
    return set((await db.execute(
        select(LogTransaction.reqid).where(LogTransaction.reqid.like("t-%")))).scalars())


async def _facts(db) -> set[str]:
    return set((await db.execute(
        select(AnalyticsFact.item_number).where(AnalyticsFact.item_number.like("f-%")))).scalars())


async def _advisories(db) -> set[str]:
    return set((await db.execute(
        select(Advisory.dedup_key).where(Advisory.dedup_key.like("a-%")))).scalars())


@pytest.mark.asyncio
async def test_every_site_reads_one_company_and_no_row_without_one(db):
    await _plant(db)
    scoped_data.limit_session(db, DataScope(CC, all_sites=True, company="701"))
    assert await _calls(db) == {"t-701"}
    assert await _facts(db) == {"f-701"}
    assert await _advisories(db) == {"a-701"}


@pytest.mark.asyncio
async def test_a_site_reads_its_warehouse_under_the_scope_company_only(db):
    await _plant(db)
    # the site has no pairs of its own, so it stands for its warehouse
    scoped_data.limit_session(db, DataScope(CC, site_ids=("AAA",), company="702"))
    assert await _calls(db) == {"t-702"}
    assert await _facts(db) == {"f-702"}
    assert await _advisories(db) == {"a-702"}


@pytest.mark.asyncio
async def test_the_same_company_number_in_another_space_is_never_read(db):
    await _plant(db)
    scoped_data.limit_session(db, DataScope(OTHER, all_sites=True, company="701"))
    assert await _calls(db) == {"t-other-701"}
    assert await _facts(db) == {"f-other-701"}


@pytest.mark.asyncio
async def test_sign_ins_are_counted_only_where_a_tool_asks_and_the_scope_allows(db):
    await _plant(db)
    allowed = DataScope(CC, all_sites=True, company="701", may_count_unassigned_sign_ins=True)
    scoped_data.limit_session(db, allowed)
    # a general read never sees a row without a company
    assert await _calls(db) == {"t-701"}
    with scoped_data.sign_ins_included(db):
        # the sign-in only: not the token refresh, not the server check, not another company
        assert await _calls(db) == {"t-701", "t-signin"}
        assert await _facts(db) == {"f-701"}
    assert await _calls(db) == {"t-701"}


@pytest.mark.asyncio
async def test_sign_ins_stay_out_when_the_scope_does_not_allow_them(db):
    await _plant(db)
    scoped_data.limit_session(db, DataScope(CC, all_sites=True, company="701"))
    with scoped_data.sign_ins_included(db):
        assert await _calls(db) == {"t-701"}
    assert scoped_data.counts_sign_ins(db) is False


# --- building the scope ------------------------------------------------------------------------

async def _wipe() -> None:
    async with async_session() as s:
        await s.execute(delete(TenantCompany).where(TenantCompany.customer_code.in_((CC, OTHER))))
        await s.execute(delete(Customer).where(Customer.customer_code.in_((CC, OTHER))))
        await s.commit()


@pytest.fixture
async def space():
    await _wipe()
    async with async_session() as s:
        s.add_all([Customer(customer_code=CC), Customer(customer_code=OTHER)])
        await s.commit()

    async def record(*companies: tuple[str, str]) -> None:
        async with async_session() as s:
            s.add_all([TenantCompany(customer_code=CC, company=company, state=state,
                                     first_seen_at=AT, last_seen_at=AT)
                       for company, state in companies])
            await s.commit()

    yield record
    await _wipe()


@pytest.mark.asyncio
async def test_a_person_scope_names_the_one_enabled_company(space):
    await space(("701", ENABLED))
    async with async_session() as db:
        scope = await scoped_data.scope_for(db, _record(all_sites=True), customer_code=CC)
    assert (scope.company, scope.is_closed, scope.may_count_unassigned_sign_ins) == ("701", False, True)


@pytest.mark.asyncio
async def test_a_second_company_seen_in_the_space_ends_the_sign_in_exception(space):
    await space(("701", ENABLED), ("702", NOT_CONFIGURED))
    async with async_session() as db:
        scope = await scoped_data.scope_for(db, _record(all_sites=True), customer_code=CC)
    assert (scope.company, scope.may_count_unassigned_sign_ins) == ("701", False)


@pytest.mark.asyncio
async def test_a_person_limited_to_sites_never_gets_the_sign_in_exception(space):
    await space(("701", ENABLED))
    async with async_session() as db:
        scope = await scoped_data.scope_for(db, _record("AAA"), customer_code=CC)
    assert (scope.company, scope.may_count_unassigned_sign_ins) == ("701", False)


@pytest.mark.asyncio
async def test_a_space_with_no_enabled_company_is_read_by_nobody(space):
    await space(("701", NOT_CONFIGURED), ("702", DISABLED))
    async with async_session() as db:
        scope = await scoped_data.scope_for(db, _record(all_sites=True), customer_code=CC)
    assert scope.is_closed and scope.company is None
    assert "Admin" in scope.note


@pytest.mark.asyncio
async def test_a_space_with_two_enabled_companies_is_closed_until_one_is_chosen(space):
    await space(("701", ENABLED), ("702", ENABLED))
    async with async_session() as db:
        scope = await scoped_data.scope_for(db, _record(all_sites=True), customer_code=CC)
    assert scope.is_closed and scope.company is None


@pytest.mark.asyncio
async def test_a_group_of_sites_reads_within_the_enabled_company_too(space):
    await space(("701", ENABLED))
    async with async_session() as db:
        every = await scoped_data.sites_scope(db, CC, all_sites=True, site_ids=())
        one = await scoped_data.sites_scope(db, CC, all_sites=False, site_ids=["AAA"])
    assert (every.company, every.all_sites, every.may_count_unassigned_sign_ins) == ("701", True, False)
    assert (one.company, one.site_ids) == ("701", ("AAA",))


@pytest.mark.asyncio
async def test_narrowing_keeps_the_company_and_drops_the_sign_in_exception(space):
    await space(("701", ENABLED))
    async with async_session() as db:
        scope = await scoped_data.scope_for(db, _record(all_sites=True), customer_code=CC)
        cut = await scoped_data.narrow(db, scope, all_sites=False, site_ids=["AAA"])
    assert (cut.company, cut.site_ids, cut.may_count_unassigned_sign_ins) == ("701", ("AAA",), False)


# --- the activity tool: the one place sign-ins are still counted --------------------------------

async def _activity(db, scope: DataScope) -> dict:
    import json
    from app.services.analytics_agent import activity_tools
    scoped_data.limit_session(db, scope)
    args = {"start": "2026-09-10T00:00:00+00:00", "end": "2026-09-11T00:00:00+00:00",
            "by": "method"}
    return json.loads(await activity_tools.run_activity_tool(db, CC, "wms_activity", args))


@pytest.mark.asyncio
async def test_the_activity_tool_keeps_the_sign_in_count_for_who_could_see_it(db):
    await _plant(db)
    out = await _activity(db, DataScope(CC, all_sites=True, company="701",
                                        may_count_unassigned_sign_ins=True))
    methods = {row["dimensions"][0]: row["calls"] for row in out["rows"]}
    # the company's own call and the sign-in; not the token refresh, not another company's call
    assert methods == {"Pick": 1, "CheckOperator": 1}
    assert "logins" not in out


@pytest.mark.asyncio
async def test_the_activity_tool_says_unavailable_when_a_second_company_was_seen(db):
    await _plant(db)
    out = await _activity(db, DataScope(CC, all_sites=True, company="701"))
    methods = {row["dimensions"][0]: row["calls"] for row in out["rows"]}
    assert methods == {"Pick": 1}
    assert out["logins"] == "unavailable"
    assert any("not available" in note for note in out["notes"])


@pytest.mark.asyncio
async def test_the_activity_tool_is_unchanged_for_a_person_limited_to_sites(db):
    await _plant(db)
    out = await _activity(db, DataScope(CC, site_ids=("AAA",), company="701"))
    methods = {row["dimensions"][0]: row["calls"] for row in out["rows"]}
    assert methods == {"Pick": 1} and "logins" not in out
