"""Chunk 338: a location is judged on every lot of its latest count session, added up.

A Quick Stock Count reports one line per lot, and the lines of one session share the count's
`InventoryNumber`. The agent used to keep only the latest line per item and location, so a
location holding two lots was judged on one of them, chosen by a few milliseconds; when both
lines had the same millisecond it raised two findings with one key (garlic at K04B, 14 Dec 2026:
lots counted 0 of 7 and 28 of 40, really 28 of 47). 46% of the count sessions of the last 30
days on live data covered more than one lot.

Pinned here
-----------
    sum       the lots of the latest session are added up into one count of the location
    session   an older session's lots are not mixed in
    recount   a lot counted twice in one session counts once, with its later line
    fallback  lines without a count number fall back to the latest moment, still added up
    one key   every location gives exactly one finding
"""
import uuid
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import delete

from app.config.database import async_session
from app.persistence.models.analytics_fact import AnalyticsFact
from app.persistence.models.analytics_lookup import AnalyticsLookupValue
from app.persistence.models.customer import Customer
from app.services.advisories.agents import stock as stock_agent

CC = "test_c338"
TZ = ZoneInfo("Europe/London")
NOW = datetime(2026, 12, 14, 13, 0, tzinfo=timezone.utc)
BEGINNING = datetime(2000, 1, 1, tzinfo=timezone.utc)


async def _wipe() -> None:
    async with async_session() as db:
        for model in (AnalyticsFact, AnalyticsLookupValue):
            await db.execute(delete(model).where(model.customer_code == CC))
        await db.execute(delete(Customer).where(Customer.customer_code == CC))
        await db.commit()


@pytest.fixture(autouse=True)
async def _customer():
    await _wipe()
    async with async_session() as db:
        db.add(Customer(customer_code=CC, display_name="C338", timezone="Europe/London"))
        await db.commit()
    yield
    await _wipe()


def _line(minutes_ago: float, lot: str, counted: str, balance: str, *, count_no: str | None = "541",
          item: str = "104562", location: str = "K04B") -> AnalyticsFact:
    when = NOW - timedelta(minutes=minutes_ago)
    attributes = {"Location": location, "CountedQuantity": counted, "BalanceQuantity": balance,
                  "LotNumber": lot}
    if count_no is not None:
        attributes["InventoryNumber"] = count_no
    return AnalyticsFact(
        id=uuid.uuid4(), customer_code=CC, source_transaction_id=uuid.uuid4(),
        source_started_at=when, source_version_hash=uuid.uuid4().hex[:8], revision=1,
        event_time=when, business_date=when.astimezone(TZ).date(), method="ReportCount",
        status="success", transaction_name="Quick Stock Count", company="915", warehouse="BRI",
        item_number=item, user_name="COUNTER1", created_at=when, attributes=attributes)


def _each(item: str = "104562") -> AnalyticsLookupValue:
    return AnalyticsLookupValue(customer_code=CC, company="915", lookup="item description", key=item,
                                attribute="basic_uom", value="EA", valid_from=BEGINNING,
                                first_seen_at=BEGINNING, last_seen_at=BEGINNING)


async def _counts(*rows) -> list[dict]:
    async with async_session() as db:
        db.add_all(rows)
        await db.commit()
        return await stock_agent.latest_counts(db, CC, NOW - timedelta(hours=stock_agent.LOOKBACK_HOURS))


async def test_the_lots_of_the_latest_session_are_added_up():
    (count,) = await _counts(_line(30, "2612081199", "0", "7"), _line(30, "2612111240", "28", "40"))
    assert (count["counted"], count["balance"], count["lots"]) == ("28", "47", 2)


async def test_an_older_sessions_lots_are_not_mixed_in():
    (count,) = await _counts(
        _line(300, "2612081199", "7", "21", count_no="540"), _line(300, "2612111240", "40", "40", count_no="540"),
        _line(30, "2612111240", "28", "40", count_no="541"))
    assert (count["counted"], count["balance"], count["lots"]) == ("28", "40", 1)


async def test_a_lot_counted_twice_in_one_session_counts_once_with_its_later_line():
    (count,) = await _counts(
        _line(40, "2612081199", "3", "7"), _line(31, "2612081199", "5", "7"),
        _line(30, "2612111240", "40", "40"))
    assert (count["counted"], count["balance"], count["lots"]) == ("45", "47", 2)


async def test_lines_without_a_count_number_fall_back_to_the_latest_moment():
    (count,) = await _counts(
        _line(300, "A", "9", "9", count_no=None),
        _line(30, "A", "1", "4", count_no=None), _line(30, "B", "2", "2", count_no=None))
    assert (count["counted"], count["balance"], count["lots"]) == ("3", "6", 2)


async def test_a_two_lot_location_gives_one_finding_on_its_total():
    async with async_session() as db:
        db.add_all([_line(30, "2612081199", "0", "7"), _line(30, "2612111240", "28", "40"), _each()])
        await db.commit()
        found = [f for f in await stock_agent.run(db, CC, NOW, TZ) if f.kind == "count_gap"]
    (finding,) = found
    assert finding.severity == "high"
    assert (finding.source["counted"], finding.source["balance"], finding.source["gap"]) == ("28", "47", "-19")
    assert finding.source["lots"] == 2
