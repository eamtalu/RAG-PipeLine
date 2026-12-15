"""Chunk 340: a stock read that was cut off or failed never clears an open issue.

The store clears every open row the agent no longer finds, so a read that saw only part of the data
told it "fixed" about problems that were still there (Codex review, 15 Dec 2026): an item short on
6 releases past the 500th row of the release read, a lot dropped by the count read's cap, or every
release short at once when the release read failed.

Pinned here
-----------
    truncated  a release read cut at its limit keeps the open rows it did not reach
    failed     a release read that fails keeps every open release short
    capped     a count read that hits its cap judges nothing and keeps every open count gap
    location   a count with no location raises nothing, as before chunk 338
    wording    the Health check says what the release rule now does
"""
import uuid
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import delete, select

from app.config.database import async_session
from app.persistence.models.advisory import Advisory
from app.persistence.models.analytics_fact import AnalyticsFact
from app.persistence.models.customer import Customer
from app.services.advisories import store
from app.services.advisories.agents import stock as stock_agent
from app.services.analytics.settle_reads import ReadProblem
from app.services.checks import registry as checks

CC = "test_c340"
TZ = ZoneInfo("Europe/London")
NOW = datetime(2026, 12, 15, 9, 0, tzinfo=timezone.utc)


async def _wipe() -> None:
    async with async_session() as db:
        for model in (AnalyticsFact, Advisory):
            await db.execute(delete(model).where(model.customer_code == CC))
        await db.execute(delete(Customer).where(Customer.customer_code == CC))
        await db.commit()


@pytest.fixture(autouse=True)
async def _customer():
    await _wipe()
    async with async_session() as db:
        db.add(Customer(customer_code=CC, display_name="C340", timezone="Europe/London"))
        await db.commit()
    yield
    await _wipe()


def _count(item: str, location: str | None, counted: str, balance: str) -> AnalyticsFact:
    when = NOW - timedelta(minutes=30)
    attributes = {"CountedQuantity": counted, "BalanceQuantity": balance, "InventoryNumber": "541"}
    if location is not None:
        attributes["Location"] = location
    return AnalyticsFact(
        id=uuid.uuid4(), customer_code=CC, source_transaction_id=uuid.uuid4(),
        source_started_at=when, source_version_hash=uuid.uuid4().hex[:8], revision=1,
        event_time=when, business_date=when.astimezone(TZ).date(), method="ReportCount",
        status="success", transaction_name="Quick Stock Count", company="915", warehouse="BRI",
        item_number=item, user_name="COUNTER1", created_at=when, attributes=attributes)


def _releases(*rows, truncated: bool = False):
    async def read(_db, _spec, _customer):
        return {"truncated": truncated, "rows": [
            {"dimensions": [item, f"Item {item}", "BRI", "915"], "rows": n, "shortfall": "-5"} for item, n in rows]}
    return read


async def _run_twice(monkeypatch, first, second) -> dict[str, str]:
    """Run the agent and reconcile twice, the release read swapped between; status per dedup key."""
    async with async_session() as db:
        for read in (first, second):
            monkeypatch.setattr(stock_agent, "aggregate_releases", read)
            found = await stock_agent.run(db, CC, NOW, TZ)
            await store.reconcile(db, CC, "stock", found, now=NOW,
                                  keep_kinds=getattr(found, "incomplete", frozenset()))
        await db.commit()
        rows = (await db.execute(select(Advisory).where(Advisory.customer_code == CC))).scalars()
        return {row.dedup_key: row.status for row in rows}


async def test_a_release_read_cut_at_its_limit_keeps_the_open_rows_it_did_not_reach(monkeypatch):
    status = await _run_twice(monkeypatch, _releases(("1", 26), ("2", 6)),
                              _releases(("1", 26), truncated=True))
    assert status == {"chronic:1:BRI": "open", "chronic:2:BRI": "open"}


async def test_a_complete_release_read_still_clears_what_it_no_longer_finds(monkeypatch):
    status = await _run_twice(monkeypatch, _releases(("1", 26), ("2", 6)), _releases(("1", 26)))
    assert status == {"chronic:1:BRI": "open", "chronic:2:BRI": "resolved"}


async def test_a_release_read_that_fails_keeps_every_open_release_short(monkeypatch):
    async def broken(_db, _spec, _customer):
        raise ReadProblem("settlement unavailable")

    status = await _run_twice(monkeypatch, _releases(("1", 26), ("2", 6)), broken)
    assert status == {"chronic:1:BRI": "open", "chronic:2:BRI": "open"}


async def test_a_count_read_that_hits_its_cap_judges_nothing_and_keeps_the_open_gaps(monkeypatch):
    async with async_session() as db:
        db.add_all([_count("10", "A01A", "10", "30"), _count("11", "A02A", "0", "9")])
        await db.commit()
    none = _releases()
    async with async_session() as db:
        monkeypatch.setattr(stock_agent, "aggregate_releases", none)
        first = await stock_agent.run(db, CC, NOW, TZ)
        await store.reconcile(db, CC, "stock", first, now=NOW)
        monkeypatch.setattr(stock_agent, "MAX_COUNT_LINES", 1)
        second = await stock_agent.run(db, CC, NOW, TZ)
        assert [f for f in second if f.kind == "count_gap"] == []
        assert "count_gap" in second.incomplete
        await store.reconcile(db, CC, "stock", second, now=NOW, keep_kinds=second.incomplete)
        await db.commit()
        rows = (await db.execute(select(Advisory).where(Advisory.customer_code == CC))).scalars()
        assert {row.dedup_key: row.status for row in rows} == {
            "count:10:A01A:BRI": "open", "count:11:A02A:BRI": "open"}


async def test_a_count_with_no_location_raises_nothing():
    async with async_session() as db:
        db.add(_count("12", None, "0", "40"))
        await db.commit()
        counts = await stock_agent.latest_counts(db, CC, NOW - timedelta(hours=24))
    assert counts == []


def test_the_health_check_says_what_the_release_rule_does():
    (check,) = [c for c in checks.CHECKS if c.id == "short_again"]
    assert "five or more releases" in check.what
    assert "does not fail" not in check.what
