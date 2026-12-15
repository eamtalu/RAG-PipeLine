"""Chunk 335: a stock issue's level follows the size of the gap in the item's own unit.

Pinned here
-----------
    unit      the basic unit comes from the item description lookup of the count's own company
    levels    two cases short is high, 2 kg medium, a small each gap low, rounding dust nothing
    share     high needs 2% of the balance, medium and low a tenth (chunks 337 and 339)
    empty     a location counted empty with real stock stays high in any unit
    unknown   an item with no known unit is medium at most, unless it counted empty
    reason    every finding carries its unit and the sentence that explains its level
    releases  an item short on several releases is levelled by how many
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

CC = "test_c335"
TZ = ZoneInfo("Europe/London")
NOW = datetime(2026, 12, 14, 9, 0, tzinfo=timezone.utc)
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
        db.add(Customer(customer_code=CC, display_name="C335", timezone="Europe/London"))
        await db.commit()
    yield
    await _wipe()


def _count(item: str, location: str, counted: str, balance: str, company: str = "915") -> AnalyticsFact:
    when = NOW - timedelta(minutes=30)
    return AnalyticsFact(
        id=uuid.uuid4(), customer_code=CC, source_transaction_id=uuid.uuid4(),
        source_started_at=when, source_version_hash=uuid.uuid4().hex[:8], revision=1,
        event_time=when, business_date=when.astimezone(TZ).date(), method="ReportCount",
        status="success", transaction_name="Quick Stock Count", company=company, warehouse="BRI",
        item_number=item, user_name="COUNTER1", created_at=when,
        attributes={"Location": location, "CountedQuantity": counted, "BalanceQuantity": balance})


def _unit(item: str, unit: str, company: str = "915") -> AnalyticsLookupValue:
    return AnalyticsLookupValue(customer_code=CC, company=company, lookup="item description", key=item,
                                attribute="basic_uom", value=unit, valid_from=BEGINNING,
                                first_seen_at=BEGINNING, last_seen_at=BEGINNING)


async def _findings(*rows) -> dict[str, object]:
    async with async_session() as db:
        db.add_all(rows)
        await db.commit()
        found = await stock_agent.run(db, CC, NOW, TZ)
    return {f.source["item"]: f for f in found if f.kind == "count_gap"}


async def test_the_gap_is_judged_in_the_items_own_unit():
    found = await _findings(
        _count("1", "A01A", "8", "10"), _unit("1", "CS"),       # 2 cases short
        _count("2", "A02A", "8", "10"), _unit("2", "KG"),       # 2 kg short
        _count("3", "A03A", "7", "10"), _unit("3", "EA"),       # 3 each short
        _count("4", "A04A", "3", "4"), _unit("4", "CS"),        # 1 case short of 4
        _count("13", "A05A", "199", "200"), _unit("13", "CS"))  # 1 case of 200: under a tenth
    assert {item: f.severity for item, f in found.items()} == {
        "1": "high", "2": "medium", "3": "low", "4": "medium"}
    assert found["1"].source["unit"] == "CS"
    assert found["1"].source["level_reason"] == "High: 2 cases or more, and 2% of the balance or more"
    assert "2 cases short" in found["1"].evidence


async def test_rounding_dust_is_not_an_issue_and_an_empty_location_is_high_from_the_medium_limit():
    # owner 15 Dec 2026 (option b): an empty location is high only when the system expected at
    # least the medium limit; 0.2 kg expected and none found is worth a look, not the same urgency
    found = await _findings(
        _count("5", "B01A", "0", "0.000001"), _unit("5", "KG"),
        _count("6", "B02A", "0", "1"), _unit("6", "EA"),
        _count("9", "B03A", "0", "0.2"), _unit("9", "KG"),
        _count("10", "B04A", "0", "2"), _unit("10", "KG"),
        _count("11", "B05A", "0", "1"), _unit("11", "CS"))
    assert "5" not in found
    assert {item: found[item].severity for item in ("6", "9", "10", "11")} == {
        "6": "medium", "9": "medium", "10": "high", "11": "high"}
    assert found["9"].source["level_reason"] == "Medium: counted empty, the system had 0.2 kg, under 2 kg"
    assert found["10"].source["level_reason"] == "High: counted empty, the system has 2 kg"


async def test_an_item_with_no_known_unit_is_medium_at_most():
    found = await _findings(
        _count("7", "C01A", "2", "40"),                         # 95% short, unit unknown
        _count("8", "C02A", "40", "2", company="920"), _unit("8", "EA", company="915"))
    assert (found["7"].severity, found["7"].source["unit"]) == ("medium", None)
    assert found["7"].source["level_reason"] == "Medium at most: the unit of this item is not known"
    # another company's unit for the same item number is not this company's
    assert found["8"].source["unit"] is None


async def test_an_empty_location_with_no_known_unit_is_medium_and_says_so():
    # owner 15 Dec 2026: the empty count is real, but a missing unit is not proof of urgency
    found = await _findings(_count("12", "D01A", "0", "40"))
    assert (found["12"].severity, found["12"].source["unit"]) == ("medium", None)
    assert found["12"].source["level_reason"] == "Medium: counted empty, unit unknown, so the size cannot be judged"


async def test_an_item_short_on_several_releases_is_raised_from_five_with_no_top_ten(monkeypatch):
    # owner 15 Dec 2026: raise from 5 releases in 7 days, every such item, not only the top 10;
    # an item short on 3 or 4 is for a report, not the issue queue
    asked = {}

    async def releases(_db, spec, _customer):
        asked.update(spec)
        rows = [{"dimensions": ["104568", "Ginger", "BRI", "915"], "rows": 26, "shortfall": "-30"},
                {"dimensions": ["104569", "Basil", "BRI", "915"], "rows": 3, "shortfall": "-2"}]
        rows += [{"dimensions": [str(200000 + i), f"Item {i}", "BRI", "915"], "rows": 6, "shortfall": "-1"}
                 for i in range(14)]
        return {"rows": rows}

    monkeypatch.setattr(stock_agent, "aggregate_releases", releases)
    async with async_session() as db:
        found = {f.source["item"]: f for f in await stock_agent.run(db, CC, NOW, TZ)}
    assert asked["limit"] > 10
    assert found["104568"].severity == "high"
    assert found["104568"].source["level_reason"] == "High: short on 10 releases or more"
    assert "104569" not in found
    assert sum(f.severity == "medium" for f in found.values()) == 14


async def test_a_medium_gap_must_also_be_a_tenth_of_the_balance():
    # chunk 337, owner 15 Dec 2026: 2.8 kg on 161 kg of squash is weighing error, not an issue;
    # high stays by size alone, so 12 kg on 500 kg is still high
    found = await _findings(
        _count("20", "E01A", "158", "160.8"), _unit("20", "KG"),    # 2.8 kg, 1.7%
        _count("21", "E02A", "5", "4"), _unit("21", "CS"),           # 1 case, 25%
        _count("22", "E03A", "488", "500"), _unit("22", "KG"),       # 12 kg, 2.4%
        _count("23", "E04A", "23.5", "26"), _unit("23", "KG"))       # 2.5 kg, 9.6%
    assert "20" not in found and "23" not in found
    assert (found["21"].severity, found["22"].severity) == ("medium", "high")


async def test_a_high_gap_must_also_be_two_percent_of_the_balance():
    # chunk 339, owner 15 Dec 2026 (option c): 13 lemons short of 1,353 (1%) is counting error on
    # a big balance, not an issue; 10.5 kg over on 193.5 kg of pineapple (5%) stays high
    found = await _findings(
        _count("30", "F01A", "1340", "1353"), _unit("30", "EA"),     # 13 each, 1.0%
        _count("31", "F02A", "820", "835"), _unit("31", "KG"),       # 15 kg, 1.8%
        _count("32", "F03A", "204", "193.5"), _unit("32", "KG"),     # 10.5 kg over, 5.4%
        _count("33", "F04A", "490", "500"), _unit("33", "KG"))       # 10 kg, exactly 2%
    assert "30" not in found and "31" not in found
    assert (found["32"].severity, found["33"].severity) == ("high", "high")
    assert found["32"].source["level_reason"] == "High: 10 kg or more, and 2% of the balance or more"
