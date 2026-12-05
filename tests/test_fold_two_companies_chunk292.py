"""Chunk 292: the real fold keeps two companies apart when they use the same pick line number.

tests/test_settled_lookup_company_chunk292.py pins the settle and lookup rules on planted facts.
This one goes through the whole processing path the live server runs: a WMS call as Stage 2
leaves it (a transaction with its company and its response entry), then `consume_tenant`, which
builds the fact, harvests the list lookup and settles. Made-up company numbers on purpose.
"""
import uuid
from datetime import timedelta

from sqlalchemy import select

from app.config.database import async_session
from app.persistence.models.analytics_lookup import AnalyticsLookupValue
from app.persistence.models.analytics_pending_window import AnalyticsPendingWindow
from app.persistence.models.job import Job
from app.persistence.models.log_entry import LogEntry, LogEntryType
from app.persistence.models.log_entry_assignment import LogEntryAssignment
from app.persistence.models.log_transaction import LogTransaction, LogTransactionStatus
from app.services import scoped_data
from app.services.analytics import consume as n3
from app.services.analytics import lookup_store
from app.services.scoped_data import DataScope
from tests.test_pick_line_live_harvest_chunk211 import CC, T0, WIDE, clean  # noqa: F401


async def _plant_pick_lists(*calls: tuple[str | None, list[dict]]) -> None:
    """One `ListPickLinesByUser` call per (company, lines), a minute apart, then the fold."""
    async with async_session() as db:
        job = Job(customer_code=CC, filename="t.log", document_type="transaction_log",
                  storage_key=f"{CC}/{uuid.uuid4().hex}/t.log", status="completed")
        db.add(job)
        await db.flush()
        for n, (company, lines) in enumerate(calls):
            at = T0 + timedelta(minutes=n)
            txn = LogTransaction(customer_code=CC, job_id=job.id, sealed=True, started_at=at,
                                 ended_at=at + timedelta(seconds=2), date=at.date(), duration_ms=900,
                                 method="ListPickLinesByUser", transaction_name="Stock Pick",
                                 status=LogTransactionStatus.success, row_fingerprint=f"fp-{n}", attributes={},
                                 company=company, warehouse="AAA" if company else None)
            db.add(txn)
            await db.flush()
            entry = LogEntry(customer_code=CC, job_id=job.id, timestamp=at + timedelta(seconds=1), line_number=1,
                             raw_body="resp", entry_hash=uuid.uuid4().hex, source_file="S/x.log", level="INFO",
                             entry_type=LogEntryType("response"), fields={"reqid": f"r-{n}", "response": lines})
            db.add(entry)
            await db.flush()
            db.add(LogEntryAssignment(customer_code=CC, entry_id=entry.id, entry_ts=entry.timestamp,
                                      transaction_id=txn.id, seq=0))
        db.add(AnalyticsPendingWindow(customer_code=CC, range_start=T0 - WIDE, range_end=T0 + WIDE))
        await db.commit()
    await n3.consume_tenant(CC)


async def test_the_fold_keeps_the_same_pick_line_number_of_two_companies_apart():
    # both companies' pick lists carry line 620498: another delivery and another location each
    await _plant_pick_lists(
        ("701", [{"ReportingNumber": "620498", "Location": "H01B", "DeliveryNumber": "33344"}]),
        ("702", [{"ReportingNumber": "620498", "Location": "Z99Z", "DeliveryNumber": "70001"}]),
        (None, [{"ReportingNumber": "620498", "Location": "N00N", "DeliveryNumber": "00000"}]))
    async with async_session() as db:
        values = (await db.execute(select(AnalyticsLookupValue).where(
            AnalyticsLookupValue.customer_code == CC))).scalars().all()
        stored = sorted((str(v.company), v.attribute, v.value) for v in values)
        assert stored == [("701", "DeliveryNumber", "33344"), ("701", "Location", "H01B"),
                          ("702", "DeliveryNumber", "70001"), ("702", "Location", "Z99Z"),
                          ("None", "DeliveryNumber", "00000"), ("None", "Location", "N00N")]
    # each company reads its own line; neither reads the line no company told
    for company, delivery in (("701", "33344"), ("702", "70001")):
        async with scoped_data.open_session(async_session, DataScope(CC, all_sites=True, company=company)) as db:
            resolver = await lookup_store.resolver(db, CC, {"pick line": ["620498"]})
            assert resolver.value("pick line", "620498", "DeliveryNumber", T0) == delivery
