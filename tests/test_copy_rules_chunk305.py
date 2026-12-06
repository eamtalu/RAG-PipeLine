"""Chunk 305: a test space gets its live space's analytics rules, and keeps its own data.

The owner, 6 Dec 2026: "test should mimic all the live rules but data should be used whatever is in
test company site". The rules are the space's lookups, settlements, field meanings and metrics; the
copy writes only into the linked test space, never overwrites a rule the test space already has, and
builds the new lookups and settlements from the test space's own facts. Made-up spaces and values.
"""

import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import delete, func, select

from app.config.database import async_session
from app.persistence.models.analytics_fact import AnalyticsFact
from app.persistence.models.analytics_field_meaning import AnalyticsFieldMeaning
from app.persistence.models.analytics_field_registry import AnalyticsFieldRegistry
from app.persistence.models.analytics_lookup import AnalyticsLookup, AnalyticsLookupValue
from app.persistence.models.analytics_metric import AnalyticsMetric
from app.persistence.models.analytics_settlement import AnalyticsSettledRow, AnalyticsSettlement
from app.persistence.models.customer import Customer, LogSpaceEnvironment, LogSpaceKind
from app.services.test_mode import rules as test_rules

LIVE, TEST, LONE = "test_c305_live", "test_c305_test", "test_c305_lone"
NOW = datetime.now(timezone.utc).replace(microsecond=0)
ACTOR = "test:copy"

ITEM_LOOKUP = {
    "name": "item description", "key_field": "item_number",
    "attributes": [{"name": "ItemDescription", "stable": True, "on_conflict": "first_wins",
                    "sources": [{"method": "GetOldestItemBalanceAPI", "key_field": "item_number",
                                 "value_field": "resp.ItemDescription"}]}],
}
PICK_RELEASE = {
    "key": ["attr:ReportingNumber"], "carry": ["delivery_number", "warehouse"], "reads": ["ConfirmPickLine"],
    "values": [{"name": "picked", "rule": "sum", "field": "attr:QuantityPicked", "statuses": ["success"]},
               {"name": "calls", "rule": "count"}],
}
METRIC = {
    "name": "consumption_by_item", "dimensions": ["method", "item_number"],
    "measures": [{"name": "quantity", "only": ["pick"], "field": "quantity", "statuses": ["success"],
                  "aggregation": "sum"}],
    "filter": {"methods": ["ConfirmPickLine"]}, "grains": ["hourly", "daily", "monthly"],
}
RULE_MODELS = (AnalyticsLookupValue, AnalyticsLookup, AnalyticsSettledRow, AnalyticsSettlement,
               AnalyticsFieldMeaning, AnalyticsMetric, AnalyticsFieldRegistry, AnalyticsFact)


async def _wipe() -> None:
    async with async_session() as s:
        for model in RULE_MODELS:
            await s.execute(delete(model).where(model.customer_code.in_((LIVE, TEST, LONE))))
        for code in (TEST, LONE, LIVE):
            await s.execute(delete(Customer).where(Customer.customer_code == code))
        await s.commit()


def _fact(space: str, method: str, minutes: int, attributes: dict, *, company: str = "940",
          warehouse: str = "LON", item: str | None = "104568") -> AnalyticsFact:
    when = NOW - timedelta(hours=2) + timedelta(minutes=minutes)
    return AnalyticsFact(
        id=uuid.uuid4(), customer_code=space, source_transaction_id=uuid.uuid4(), source_started_at=when,
        source_version_hash=uuid.uuid4().hex[:8], revision=1, event_time=when, business_date=when.date(),
        method=method, status="success", quantity_classification="pick", company=company,
        warehouse=warehouse, delivery_number="27907", item_number=item, attributes=attributes, created_at=when)


@pytest.fixture(autouse=True)
async def spaces():
    """A live space with one rule of each kind, its linked test space with the fields approved and a
    few calls of company 940 at London, and a test space linked to nothing."""
    await _wipe()
    async with async_session() as db:
        db.add(Customer(customer_code=LIVE, display_name="Live", kind=LogSpaceKind.permanent,
                        environment=LogSpaceEnvironment.live))
        await db.flush()
        db.add(Customer(customer_code=TEST, display_name="Test", kind=LogSpaceKind.permanent,
                        environment=LogSpaceEnvironment.test, test_of=LIVE))
        db.add(Customer(customer_code=LONE, display_name="Lone", kind=LogSpaceKind.permanent,
                        environment=LogSpaceEnvironment.test))
        db.add(AnalyticsLookup(customer_code=LIVE, name=ITEM_LOOKUP["name"], key_field="item_number",
                               attributes=ITEM_LOOKUP["attributes"], enabled=True, created_by="amin"))
        db.add(AnalyticsSettlement(customer_code=LIVE, name="pick_release", definition=PICK_RELEASE,
                                   enabled=True, created_by="amin"))
        db.add(AnalyticsFieldMeaning(customer_code=LIVE, field="QuantityPicked", kind="measure", unit="units",
                                     description="Units the picker confirmed on the line.",
                                     reviewed_at=NOW, reviewed_by="amin"))
        db.add(AnalyticsMetric(customer_code=LIVE, created_by="amin", status="active",
                               backfilled_through=NOW.date(), **METRIC))
        for space in (LIVE, TEST):
            for method, source, field in (("ConfirmPickLine", "request", "ReportingNumber"),
                                          ("ConfirmPickLine", "request", "QuantityPicked"),
                                          ("GetOldestItemBalanceAPI", "response", "resp.ItemDescription")):
                db.add(AnalyticsFieldRegistry(customer_code=space, method=method, source=source, field=field,
                                              captured=True))
        for i, (rep, qty) in enumerate((("540551", "2"), ("540551", "1"), ("540552", "4"))):
            db.add(_fact(TEST, "ConfirmPickLine", i, {"ReportingNumber": rep, "QuantityPicked": qty}))
        db.add(_fact(TEST, "GetOldestItemBalanceAPI", 5, {"resp.ItemDescription": "Ginger"}))
        await db.commit()
    yield
    await _wipe()


async def _count(model, space: str) -> int:
    async with async_session() as db:
        return await db.scalar(select(func.count()).select_from(model).where(model.customer_code == space))


async def _copy(space: str = TEST) -> test_rules.RulesCopy:
    async with async_session() as db:
        return await test_rules.copy_from_live(db, space, actor=ACTOR)


# ==================================================== 1. what is copied


async def test_every_live_rule_is_copied_into_the_linked_test_space():
    report = await _copy()
    assert report.copied == {"lookups": ["item description"], "settlements": ["pick_release"],
                             "meanings": ["QuantityPicked"], "metrics": ["consumption_by_item"]}
    async with async_session() as db:
        settlement = await db.scalar(select(AnalyticsSettlement).where(AnalyticsSettlement.customer_code == TEST))
        metric = await db.scalar(select(AnalyticsMetric).where(AnalyticsMetric.customer_code == TEST))
        meaning = await db.scalar(select(AnalyticsFieldMeaning).where(AnalyticsFieldMeaning.customer_code == TEST))
    assert settlement.definition["reads"] == ["ConfirmPickLine"] and settlement.created_by == ACTOR
    assert metric.measures == METRIC["measures"] and metric.status == "active"
    # the live space's history marker is not the test space's: its rollups were never built
    assert metric.backfilled_through is None
    assert (meaning.kind, meaning.unit, meaning.reviewed_by) == ("measure", "units", "amin")


async def test_the_live_space_is_not_changed():
    before = [await _count(model, LIVE) for model in RULE_MODELS]
    await _copy()
    assert [await _count(model, LIVE) for model in RULE_MODELS] == before


# ==================================================== 2. built from the test space's own data


async def test_the_new_settlement_settles_the_test_spaces_own_calls_with_their_company():
    report = await _copy()
    assert report.settled == {"pick_release": 2}
    async with async_session() as db:
        rows = (await db.execute(select(AnalyticsSettledRow).where(
            AnalyticsSettledRow.customer_code == TEST).order_by(AnalyticsSettledRow.key))).scalars().all()
    assert [(r.key, r.company, r.warehouse, r.attributes["picked"], r.calls) for r in rows] == [
        ("540551", "940", "LON", "3", 2), ("540552", "940", "LON", "4", 1)]


async def test_the_new_lookup_is_filled_from_the_test_spaces_own_calls():
    report = await _copy()
    assert report.harvested["item description"] >= 1
    async with async_session() as db:
        values = (await db.execute(select(AnalyticsLookupValue.key, AnalyticsLookupValue.value).where(
            AnalyticsLookupValue.customer_code == TEST))).all()
    assert ("104568", "Ginger") in values


# ==================================================== 3. never overwrite, run twice safely


async def test_a_rule_the_test_space_has_is_kept_and_a_different_one_is_left_alone():
    async with async_session() as db:
        db.add(AnalyticsFieldMeaning(customer_code=TEST, field="QuantityPicked", kind="measure", unit="units",
                                     description="Units the picker confirmed on the line."))
        db.add(AnalyticsMetric(customer_code=TEST, created_by="tester", status="active",
                               **{**METRIC, "grains": ["daily"]}))
        await db.commit()
    report = await _copy()
    assert report.same["meanings"] == ["QuantityPicked"]
    assert report.different["metrics"] == ["consumption_by_item"]
    async with async_session() as db:
        metric = await db.scalar(select(AnalyticsMetric).where(AnalyticsMetric.customer_code == TEST))
    assert metric.grains == ["daily"] and metric.created_by == "tester"


async def test_a_second_copy_writes_nothing():
    await _copy()
    report = await _copy()
    assert all(names == [] for names in report.copied.values())
    assert report.settled == {} and report.harvested == {}
    assert report.same["settlements"] == ["pick_release"]


async def test_a_dry_run_reports_the_copy_and_writes_nothing():
    async with async_session() as db:
        report = await test_rules.copy_from_live(db, TEST, actor=ACTOR, should_commit=False)
    assert report.copied["settlements"] == ["pick_release"] and report.settled == {"pick_release": 2}
    for model in (AnalyticsSettlement, AnalyticsSettledRow, AnalyticsLookup, AnalyticsLookupValue,
                  AnalyticsMetric, AnalyticsFieldMeaning):
        assert await _count(model, TEST) == 0, model.__tablename__


# ==================================================== 4. refusals


async def test_a_settlement_whose_fields_the_test_space_never_approved_is_refused_not_written():
    async with async_session() as db:
        await db.execute(delete(AnalyticsFieldRegistry).where(
            AnalyticsFieldRegistry.customer_code == TEST, AnalyticsFieldRegistry.field == "QuantityPicked"))
        await db.commit()
    report = await _copy()
    assert "pick_release" in report.refused and "QuantityPicked" in " ".join(report.refused["pick_release"])
    assert await _count(AnalyticsSettlement, TEST) == 0
    assert report.copied["lookups"] == ["item description"]


@pytest.mark.parametrize("space", [LIVE, LONE, "test_c305_nowhere"])
async def test_only_a_test_space_linked_to_a_live_one_can_receive_rules(space):
    with pytest.raises(ValueError):
        await _copy(space)
    assert await _count(AnalyticsSettlement, LONE) == 0
    assert await _count(AnalyticsSettlement, TEST) == 0
