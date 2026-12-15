"""Chunk 341: a stock read that did not finish never reads as good news anywhere.

Chunk 340 kept the open issues when a read was cut off or failed, but two other readers still took
the empty result as "nothing wrong" (Codex review of PR #200, 15 Dec 2026): the Health check said
"None this week" after a failed release read, and a product watch lost "counted empty" when the
count read hit its cap. A count with no item number could also raise "Item None".

Pinned here
-----------
    health     a check whose last read did not finish says so, unless an open issue decides first
    agents     the kinds not finished come from the agents' last results; an agent that failed
               leaves every one of its checks not finished
    counts     the Health check's own count read reports a cap as not finished, not "no counts"
    watches    a capped count read assesses no stock watch, so each keeps its last status
    item       a count with no item number raises nothing, as before chunk 338
"""
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import delete

from app.config.database import async_session
from app.persistence.models.advisory import AdvisoryAgent
from app.persistence.models.analytics_fact import AnalyticsFact
from app.persistence.models.customer import Customer
from app.services.advisories.agents import stock as stock_agent
from app.services.checks import registry, site_checks
from app.services.checks.registry import Facts, IssueFact
from app.services.watchlist import readers
from app.services.watchlist import runner as watch_runner

CC = "test_c341"
TZ = ZoneInfo("Europe/London")
NOW = datetime(2026, 12, 15, 9, 0, tzinfo=timezone.utc)


def _facts(**over) -> Facts:
    base = dict(issues=(), has_counts=True, lines_today=120, lines_week=900, deliveries_today=12, fill_rate=0.991,
                fill_target=0.98, unsealed_share=0.05, calls_last_day=400, share_limit=0.20)
    return Facts(**{**base, **over})


def _by_id(checks: list[dict]) -> dict[str, dict]:
    return {c["id"]: c for c in checks}


# ==================================================== 1. the rule


def test_a_check_whose_last_read_did_not_finish_never_says_passing():
    checks = _by_id(registry.judge_all(_facts(incomplete_kinds=frozenset({"chronic_short"}))))
    assert (checks["short_again"]["status"], checks["short_again"]["result"]) == (
        "no_data", "The last read did not finish")
    # the other checks are judged as before
    assert checks["counts_match"]["status"] == "passing"


def test_an_open_issue_still_decides_when_the_read_did_not_finish():
    ginger = IssueFact(id="i", kind="chronic_short", severity="high", status="open", title="Ginger short on 26",
                       snoozed_until=None)
    checks = _by_id(registry.judge_all(_facts(issues=(ginger,), incomplete_kinds=frozenset({"chronic_short"}))))
    assert checks["short_again"]["status"] == "failing"


def test_the_kinds_not_finished_come_from_the_agents_last_results():
    assert site_checks.unfinished_from({
        "stock": {"opened": 0, "resolved": 0, "found": 3, "error": None, "incomplete": ["chronic_short"]},
        "delivery": {"opened": 0, "resolved": 0, "found": 0, "error": "ReadProblem: settlement unavailable"},
        "location": {"opened": 0, "resolved": 0, "found": 0, "error": None},
        "forecast": None,
    }) == frozenset({"chronic_short", "delivery_at_risk"})


# ==================================================== 2. the reads


async def _wipe() -> None:
    async with async_session() as db:
        for model in (AnalyticsFact, AdvisoryAgent):
            await db.execute(delete(model).where(model.customer_code == CC))
        await db.execute(delete(Customer).where(Customer.customer_code == CC))
        await db.commit()


@pytest.fixture
async def customer():
    await _wipe()
    async with async_session() as db:
        db.add(Customer(customer_code=CC, display_name="C341", timezone="Europe/London"))
        await db.commit()
    yield
    await _wipe()


def _count(item: str | None, location: str, counted: str, balance: str, *, lot: str = "L1",
           when: datetime = NOW - timedelta(minutes=30)) -> AnalyticsFact:
    return AnalyticsFact(
        id=uuid.uuid4(), customer_code=CC, source_transaction_id=uuid.uuid4(),
        source_started_at=when, source_version_hash=uuid.uuid4().hex[:8], revision=1,
        event_time=when, business_date=when.astimezone(TZ).date(), method="ReportCount",
        status="success", transaction_name="Quick Stock Count", company="915", warehouse="BRI",
        item_number=item, user_name="COUNTER1", created_at=when,
        attributes={"CountedQuantity": counted, "BalanceQuantity": balance, "InventoryNumber": "541",
                    "Location": location, "LotNumber": lot})


async def test_the_health_check_says_not_finished_after_a_capped_count_and_a_failed_release_read(
        customer, monkeypatch):
    async with async_session() as db:
        db.add_all([_count("104562", "A01A", "10", "10"), _count("104568", "A02A", "9", "9")])
        db.add(AdvisoryAgent(customer_code=CC, agent="stock", last_run_at=NOW - timedelta(minutes=5),
                             last_result={"opened": 0, "resolved": 0, "found": 0, "error": None,
                                          "incomplete": ["chronic_short"]}))
        await db.commit()
    monkeypatch.setattr(stock_agent, "MAX_COUNT_LINES", 1)
    async with async_session() as db:
        row = await site_checks.compute(db, CC, None, now=NOW)
    checks = _by_id(row["checks"])
    assert checks["counts_match"]["result"] == "The last read did not finish"
    assert checks["short_again"]["result"] == "The last read did not finish"
    assert checks["short_again"]["status"] == "no_data"


async def test_a_capped_count_read_assesses_no_stock_watch_so_each_keeps_its_status(monkeypatch):
    async def capped(_db, _cc, _since):
        return stock_agent.StockRead(rows=[], is_complete=False)

    monkeypatch.setattr(readers, "count_read", capped)
    garlic = SimpleNamespace(id=uuid.uuid4(), site_id="BRI", kind="product", entity_id="104562", entity_ref={})
    assert await watch_runner.assess_stock(None, CC, [garlic], now=NOW, tz=TZ) == {}


async def test_a_count_with_no_item_number_raises_nothing(customer):
    async with async_session() as db:
        db.add_all([_count(None, "A01A", "0", "40"), _count("", "A02A", "0", "40")])
        await db.commit()
        counts = await stock_agent.latest_counts(db, CC, NOW - timedelta(hours=24))
    assert counts == []


# ==================================================== 3. whole sessions (chunk 342)


async def test_a_session_that_straddles_the_cutoff_reads_its_whole_total(customer):
    since = NOW - timedelta(hours=24)
    async with async_session() as db:
        db.add_all([_count("104562", "K04B", "0", "7", lot="L1", when=since - timedelta(seconds=10)),
                    _count("104562", "K04B", "28", "40", lot="L2", when=since + timedelta(seconds=10))])
        await db.commit()
        counts = await stock_agent.latest_counts(db, CC, since)
    assert [(c["counted"], c["balance"], c["lots"]) for c in counts] == [("28", "47", 2)]


async def test_a_place_whose_latest_session_is_older_than_the_window_gives_nothing(customer):
    since = NOW - timedelta(hours=24)
    async with async_session() as db:
        db.add(_count("104568", "A01A", "0", "9", when=since - timedelta(hours=6)))
        await db.commit()
        counts = await stock_agent.latest_counts(db, CC, since)
    assert counts == []


# ==================================================== 4. sessions read by key (chunk 343)


async def test_a_session_longer_than_two_days_reads_whole(customer):
    since = NOW - timedelta(hours=24)
    async with async_session() as db:
        db.add_all([_count("104562", "K04B", "10", "20", lot="L1", when=since - timedelta(hours=30)),
                    _count("104562", "K04B", "0", "10", lot="L2", when=since + timedelta(hours=1))])
        await db.commit()
        counts = await stock_agent.latest_counts(db, CC, since)
    assert [(c["counted"], c["balance"]) for c in counts] == [("10", "30")]


async def test_old_lines_of_other_sessions_never_use_up_the_cap(customer, monkeypatch):
    since = NOW - timedelta(hours=24)
    old = [_count("104568", "A01A", "5", "5", when=since - timedelta(hours=6)),
           _count("104569", "A02A", "5", "5", when=since - timedelta(hours=7))]
    for line in old:
        line.attributes = {**line.attributes, "InventoryNumber": "530"}
    async with async_session() as db:
        db.add_all([*old, _count("104562", "K04B", "0", "13", when=since + timedelta(hours=20))])
        await db.commit()
    monkeypatch.setattr(stock_agent, "MAX_COUNT_LINES", 1)
    async with async_session() as db:
        read = await stock_agent.count_read(db, CC, since)
    assert read.is_complete and [(c["item"], c["counted"]) for c in read.rows] == [("104562", "0")]


async def test_a_lot_counted_more_than_a_week_before_the_window_still_counts(customer):
    since = NOW - timedelta(hours=24)
    async with async_session() as db:
        db.add_all([_count("104562", "K04B", "10", "20", lot="L1", when=since - timedelta(days=8)),
                    _count("104562", "K04B", "0", "10", lot="L2", when=since + timedelta(hours=1))])
        await db.commit()
        read = await stock_agent.count_read(db, CC, since)
    assert read.is_complete and [(c["counted"], c["balance"]) for c in read.rows] == [("10", "30")]


async def test_a_line_of_the_same_count_number_at_another_place_never_uses_up_the_cap(customer, monkeypatch):
    since = NOW - timedelta(hours=24)
    async with async_session() as db:
        db.add_all([_count("104568", "A01A", "5", "5", when=since - timedelta(hours=3)),
                    _count("104562", "K04B", "0", "13", when=since + timedelta(hours=20))])
        await db.commit()
    monkeypatch.setattr(stock_agent, "MAX_COUNT_LINES", 1)
    async with async_session() as db:
        read = await stock_agent.count_read(db, CC, since)
    assert read.is_complete and [(c["item"], c["counted"]) for c in read.rows] == [("104562", "0")]
