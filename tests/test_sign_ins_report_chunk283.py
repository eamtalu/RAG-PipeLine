"""Chunk 283 (v2 phase 2, stage 2c): the sign-ins report, in the routine library and as `/logins`.

Logins are a metric since chunk 282. This chunk shows them in the three places the owner asked
for: a ready report in the routine library, the same report in Ask as `/logins` (answered without
the model, as `/brief` is), and so as a routine, because a routine runs a question. The report is
read through a session limited to a data scope with a company, never through an open one, so it
holds one company's sign-ins and the permitted sites' only. Made-up company numbers on purpose.

Pinned here
-----------
    library   one more ready routine, "Handheld sign-ins", under Workforce
    report    today, yesterday and seven days; the people of today, busiest first; no sign-in
              gives a plain "No sign-ins today"
    scope     an open session gets no sign-ins report; a company session its own company's; a
              site its own site's; an Admin looking at one site sees that site's only
    ask       `/logins` is a report command and answers with the report's figures
    sweep     the library row of every site and of "all" carries the report, read by company
"""
import json
import uuid
from datetime import date, datetime, timedelta, timezone

import pytest
from sqlalchemy import delete

from app.config.database import async_session
from app.persistence.models.analytics_fact import AnalyticsFact, AnalyticsFactLedger
from app.persistence.models.analytics_metric import AnalyticsMetric
from app.persistence.models.analytics_pending_window import AnalyticsPendingWindow
from app.persistence.models.analytics_quality_issue import AnalyticsQualityIssue
from app.persistence.models.analytics_record_fact import AnalyticsRecordFact
from app.persistence.models.analytics_rollup import (AnalyticsDailyRollup, AnalyticsHourlyRollup,
                                                     AnalyticsMonthlyRollup)
from app.persistence.models.analytics_tenant_state import AnalyticsTenantState
from app.persistence.models.analytics_transaction_registry import AnalyticsTransactionRegistry
from app.persistence.models.customer import Customer
from app.persistence.models.job import Job
from app.persistence.models.log_transaction import LogTransaction, LogTransactionStatus
from app.persistence.repositories.site_repository import SiteRepository
from app.services import scoped_data
from app.services.access.authorization.records import AccessRecord
from app.services.analytics import consume as n3
from app.services.ask import briefs, slash
from app.services.mnp_log_ingestion.pipeline import sign_in_place
from app.services.scoped_data import DataScope
from app.services.teams import routine_reports as rr
from app.services.teams.contracts import FindingsBlock, KpisBlock
from app.services.teams.mirror import InMemoryMirrorWriter
from app.services.teams.sites import Site
from tests.company_fixtures import enabled_company

CC = "test_c283"
NOW = datetime(2026, 9, 18, 12, 0, tzinfo=timezone.utc)  # 13:00 in London
TODAY = date(2026, 9, 18)
MODELS = (AnalyticsHourlyRollup, AnalyticsDailyRollup, AnalyticsMonthlyRollup, AnalyticsRecordFact,
          AnalyticsFact, AnalyticsFactLedger, AnalyticsQualityIssue, AnalyticsPendingWindow,
          AnalyticsTenantState, AnalyticsMetric, AnalyticsTransactionRegistry, LogTransaction)
ALL = {"view_own_site": "allowed", "view_all_sites": "allowed", "ask": "allowed"}
ADMIN = AccessRecord(CC, "u-1", "Sam Lee", "admin", "Admin", "active", True, (), ALL)
SUPERVISOR = AccessRecord(CC, "u-2", "Alex Morgan", "supervisor", "Supervisor", "active", False, ("AAA",),
                          {**ALL, "view_all_sites": "no"})


# ==================================================== 1. the library and the report, no database


def test_the_library_has_the_sign_ins_report_ready_under_workforce():
    entry = next(r for r in rr.library() if r["id"] == "sign_ins")
    assert (entry["category"], entry["role"], entry["status"], entry["title"]) == (
        "Workforce", "Supervisor", "ready", "Handheld sign-ins")


def test_the_report_counts_today_yesterday_and_seven_days_and_names_todays_people():
    day = lambda back: TODAY - timedelta(days=back)  # noqa: E731
    counts = {("UA", day(0)): 3, ("UB", day(0)): 1, ("UA", day(1)): 2, ("UC", day(6)): 4,
              ("UD", day(7)): 9}  # eight days ago is outside the seven days
    report = rr.sign_ins(counts, "Brighton", NOW.astimezone(timezone.utc), today=TODAY)
    assert report["headline"] == "2 people signed in today, 4 sign-ins"
    assert [(t["label"], t["value"], t["sub"]) for t in report["tiles"]] == [
        ("Sign-ins today", "4", "2 people"), ("Sign-ins yesterday", "2", "1 person"),
        ("Last 7 days", "10", "3 people")]
    assert [f["title"] for f in report["findings"]] == ["UA signed in 3 times today", "UB signed in once today"]
    assert report["findings"][0]["detail"] == "5 sign-ins over the last 7 days"
    assert report["placeholders"][0]["label"] == "Failed sign-ins"
    kpis, findings = briefs.blocks_of(report)
    KpisBlock(**kpis)
    FindingsBlock(**findings)


def test_a_day_without_sign_ins_says_so():
    report = rr.sign_ins({("UA", TODAY - timedelta(days=2)): 2}, "Brighton", NOW, today=TODAY)
    assert report["headline"] == "No sign-ins today"
    assert report["findings"] == [] and report["tiles"][2]["value"] == "2"


def test_logins_is_a_report_command_beside_brief_and_review():
    assert slash.resolve("/logins", ADMIN).report_command == "/logins"
    assert "/logins" in slash.commands_for(SUPERVISOR)
    assert set(briefs.REPORTS_BY_COMMAND) == set(slash.REPORT_COMMANDS)


# ==================================================== 2. on rows


async def _wipe():
    async with async_session() as db:
        for model in MODELS:
            await db.execute(delete(model).where(model.customer_code == CC))
        await db.execute(delete(Job).where(Job.customer_code == CC))
        await db.execute(delete(Customer).where(Customer.customer_code == CC))
        await db.commit()


#: (user, company, warehouse, hours before NOW): five good sign-ins today across two companies
#: and two sites, one yesterday, and one today that names no place.
SIGN_INS = (("UA", "701", "AAA", 1), ("UA", "701", "AAA", 2), ("UB", "701", "AAA", 3),
            ("UC", "701", "BBB", 1), ("UD", "702", "AAA", 1), ("UA", "701", "AAA", 26),
            ("UE", None, None, 1))


@pytest.fixture
async def planted():
    await _wipe()
    async with async_session() as db:
        db.add(Customer(customer_code=CC, name="sign-ins probe", timezone="Europe/London"))
        await db.flush()
        db.add(enabled_company(CC, "701"))
        job = Job(customer_code=CC, filename="t.log", document_type="transaction_log",
                  storage_key=f"{CC}/{uuid.uuid4().hex}/t.log", status="completed")
        db.add(job)
        await db.flush()
        for user, company, warehouse, hours in SIGN_INS:
            at = NOW - timedelta(hours=hours)
            db.add(LogTransaction(
                customer_code=CC, job_id=job.id, sealed=True, started_at=at, ended_at=at,
                date=at.date(), duration_ms=100, method=sign_in_place.SIGN_IN_METHOD,
                status=LogTransactionStatus.soft, user_name=user, device_name="HH-1",
                company=company, warehouse=warehouse,
                place_source=sign_in_place.FROM_REPLY if company else None))
        db.add(AnalyticsPendingWindow(customer_code=CC, range_start=NOW - timedelta(hours=30),
                                      range_end=NOW))
        await SiteRepository(db).upsert(CC, "AAA", "Alpha", sort_order=1)
        await SiteRepository(db).upsert(CC, "BBB", "Beta", sort_order=2)
        await db.commit()
    await n3.consume_tenant(CC)
    yield
    await _wipe()


def _today(row: dict) -> str:
    return row["reports"]["sign_ins"]["tiles"][0]["value"]


async def test_an_open_session_gets_no_sign_ins_report(planted):
    async with async_session() as db:
        row = await rr.compute(db, CC, None, now=NOW)
    assert "sign_ins" not in row["reports"]


async def test_a_company_session_reads_its_own_companys_sign_ins(planted):
    async with scoped_data.open_session(async_session, DataScope(CC, all_sites=True, company="701")) as db:
        row = await rr.compute(db, CC, None, now=NOW)
    report = row["reports"]["sign_ins"]
    assert report["headline"] == "3 people signed in today, 4 sign-ins"  # not UD of 702, not UE of no place
    assert report["tiles"][1]["value"] == "1" and report["scope"] == "all sites"


async def test_a_site_session_reads_its_own_sites_sign_ins(planted):
    async with scoped_data.open_session(async_session, DataScope(CC, site_ids=("BBB",), company="701")) as db:
        row = await rr.compute(db, CC, Site("BBB", "Beta"), now=NOW)
    assert _today(row) == "1" and row["reports"]["sign_ins"]["findings"][0]["title"] == "UC signed in once today"


async def test_an_admin_looking_at_one_site_sees_that_sites_sign_ins_only(planted):
    async with scoped_data.open_session(async_session, DataScope(CC, all_sites=True, company="701")) as db:
        row = await rr.compute(db, CC, Site("AAA", "Alpha"), now=NOW)
    assert _today(row) == "3"


async def test_logins_in_ask_answers_with_the_reports_figures(planted):
    async with scoped_data.open_session(async_session, DataScope(CC, site_ids=("AAA",), company="701")) as db:
        text, blocks = await briefs.answer(db, "/logins", CC, "AAA", SUPERVISOR, now=NOW)
    assert text == "Alpha sign-ins: 2 people signed in today, 3 sign-ins."
    assert [b["type"] for b in blocks] == ["kpis", "findings"]
    async with scoped_data.open_session(async_session, DataScope(CC, site_ids=("AAA",), company="701")) as db:
        refused, none = await briefs.answer(db, "/logins", CC, "BBB", SUPERVISOR, now=NOW)
    assert "not one of your sites" in refused and none == []


async def test_the_sweep_gives_every_library_row_the_report_read_by_company(planted):
    mirror = InMemoryMirrorWriter()
    assert await rr.sweep_once(mirror, only=[CC]) == [CC]
    # the rows under the company's key, which the edge reads (chunk 288)
    rows = {sk.removeprefix("CO#701#"): json.loads(env.payload_json) for (_, sk), env in mirror.items.items()
            if sk.startswith("CO#701#")}
    headline = lambda sk: rows[sk]["reports"]["sign_ins"]["headline"]  # noqa: E731
    assert sorted(rows) == ["SITE#AAA#REPORTS", "SITE#BBB#REPORTS", "SITE#all#REPORTS"]
    # the sweep ran at the real "now", so only the shape and the company limit are checked here
    assert all("sign_ins" in row["reports"] for row in rows.values())
    assert headline("SITE#all#REPORTS") in ("No sign-ins today", "3 people signed in today, 4 sign-ins")
