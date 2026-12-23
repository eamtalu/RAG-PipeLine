"""Chunk 420: every page reads the one fill-rate figure (owner, 22 and 23 Dec 2026).

Home, the all-sites view, the site checks, Releases and the watches used to work out fill rate
themselves, on units, letting an over-pick cover a shortage. They now read the fill-rate builder
(chunk 419): each pick line's share filled, averaged, and quantities per unit kind.

Brighton orders 10 milk and 10 bread and 1 KG of cheese, and picks 12 milk, 8 bread and 0.5 KG:
milk 100%, bread 80%, cheese 50%, so the fill rate is 76.7%. The old netted figure was 97.6%
((21 - 0.5) / 21), because the extra milk covered the missing bread and the kilograms were added
to the eaches.
"""

from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from app.api.v1 import analytics as api
from app.config.database import async_session
from app.persistence.models.analytics_lookup import AnalyticsLookupValue
from app.services.report_builders import fill_rate
from app.services.teams.sites import Site
from tests.golden.plant import BODY, T0, fact, register_analytics_tenant, wipe_analytics

CC = "fillrate420"
SETTLEMENT = {**BODY, "carry": [*BODY["carry"], "warehouse"]}
BEGINNING = datetime(2000, 1, 1, tzinfo=timezone.utc)
BRIGHTON = Site("BRI", "Brighton")
LINES = [("MILK", 10, 12, "EA"), ("BREAD", 10, 8, "EA")]
EXPECTED_FILL = (1 + 0.8 + 0.5) / 3


async def _tenant() -> None:
    """The tenant with its Brighton site, so a site's report reads its own warehouses (review 3
    of chunk 422: a site the tenant does not have reads nothing)."""
    from app.persistence.repositories.site_repository import SiteRepository

    await register_analytics_tenant(CC)
    async with async_session() as db:
        await SiteRepository(db).upsert(CC, "BRI", "Brighton")
        await db.commit()


@pytest.fixture
async def planted():
    await wipe_analytics(CC)
    await _tenant()
    async with async_session() as db:
        for at, (rep, expected, picked, _unit) in enumerate(LINES):
            db.add(fact(CC, at, expected, picked, rep=rep, item=f"item-{rep}"))
        cheese = fact(CC, 2, 1, 1, rep="CHEESE", item="item-CHEESE")
        cheese.attributes = {**cheese.attributes, "ExpectedQuantity": "1",
                             "QuantityPicked": "0.5"}
        db.add(cheese)
        for rep, unit in (("MILK", "EA"), ("BREAD", "EA"), ("CHEESE", "KG")):
            db.add(AnalyticsLookupValue(
                customer_code=CC, company=None, lookup="item description", key=f"item-{rep}",
                attribute="basic_uom", value=unit, valid_from=BEGINNING,
                first_seen_at=BEGINNING, last_seen_at=BEGINNING))
        await db.commit()
        await api.create_settlement(body=SETTLEMENT, backfill=True, customer=CC, db=db)
    yield
    await wipe_analytics(CC)


WINDOW = (T0 - timedelta(hours=1), T0 + timedelta(hours=1))


async def test_the_builder_reads_the_owners_example(planted):
    async with async_session() as db:
        report = await fill_rate.read_in(db, CC, start=WINDOW[0], end=WINDOW[1], site_id="BRI")
    assert report.fill_rate == pytest.approx(EXPECTED_FILL)
    assert report.units_short == {"EA": Decimal(2), "KG": Decimal("0.5")}


async def test_home_and_the_site_checks_show_the_builders_fill_rate(planted):
    from app.services.teams import exec_home

    async with async_session() as db:
        metrics = await exec_home.window_metrics(db, CC, BRIGHTON, *WINDOW, with_pickers=False)
        daily = await exec_home.daily_fill_rates(db, CC, BRIGHTON, *WINDOW)
    assert metrics["fill_rate"] == pytest.approx(EXPECTED_FILL)
    assert list(daily.values()) == [pytest.approx(EXPECTED_FILL)]


async def test_the_all_sites_weeks_show_the_builders_fill_rate(planted):
    from app.services.teams import all_sites

    async with async_session() as db:
        weekly = await all_sites._weekly(db, CC, BRIGHTON, *WINDOW)
    assert list(weekly.values()) == [pytest.approx(EXPECTED_FILL)]


async def test_the_home_snapshot_and_the_watches_show_the_builders_fill_rate(planted,
                                                                            monkeypatch):
    from app.services.teams import home_snapshot

    monkeypatch.setattr(home_snapshot, "datetime", _Frozen)
    async with async_session() as db:
        snapshot = await home_snapshot.compute(db, CC, BRIGHTON)
    tile = next(kpi for kpi in snapshot["kpis"] if kpi["id"] == "fill_rate")
    assert tile["value"] == home_snapshot._pct(Decimal(str(EXPECTED_FILL)))


class _Frozen(datetime):
    @classmethod
    def now(cls, tz=None):
        return T0 + timedelta(minutes=30)


def test_releases_weigh_lines_and_list_shortages_per_unit():
    from app.services.teams import releases_stats as rs

    rows = [rs.to_release({"key": [rep], "event_time": T0.isoformat(),
                           "attributes": {"expected": str(expected), "picked": str(picked)},
                           "looked_up": {"item description.basic_uom": unit,
                                         "delivery.customer_name": "Hotel Grand"}})
            for rep, expected, picked, unit in [*LINES, ("CHEESE", 1, 0.5, "KG")]]
    assert rs.fill_rate(rows) == pytest.approx(EXPECTED_FILL)
    assert rs.units_short(rows) == {"EA": 2, "KG": 0.5}
    customer = rs.customer_volume(rows)[0]
    assert customer["unitsShort"] == {"EA": 2, "KG": 0.5}
    assert customer["fillRate"] == pytest.approx(EXPECTED_FILL)


# ---- Codex's first review of chunk 420 ----

async def test_r1_a_page_read_never_mixes_a_rule_edited_and_rows_rebuilt_midway(monkeypatch):
    """Home reads in a company session; the rule is rewritten and the rows rebuilt (bread now in
    full) between the definition check and the read: the page still reads one snapshot."""
    from tests import test_fill_rate_report_chunk410 as chunk410

    from app.services.teams import exec_home

    monkeypatch.setattr(chunk410, "CC", CC)
    await chunk410._plant([("BREAD", 10, 8)])
    real = fill_rate.settle_reads.grouped_at

    async def edit_then_read(*args, **kwargs):
        from sqlalchemy import select, update

        from app.persistence.models.analytics_settlement import (
            AnalyticsSettledRow,
            AnalyticsSettlement,
        )

        async with async_session() as other:
            row = (await other.execute(select(AnalyticsSettledRow).where(
                AnalyticsSettledRow.customer_code == CC))).scalar_one()
            await other.execute(update(AnalyticsSettledRow).where(
                AnalyticsSettledRow.id == row.id).values(attributes={
                    **row.attributes, "picked": "10", "shortfall": "0", "is_short": "0"}))
            await other.execute(update(AnalyticsSettlement).where(
                AnalyticsSettlement.customer_code == CC).values(
                    definition=chunk410._with_value("picked", statuses=[])))
            await other.commit()
        return await real(*args, **kwargs)

    monkeypatch.setattr(fill_rate.settle_reads, "grouped_at", edit_then_read)
    async with async_session() as db:
        figure = await exec_home.site_fill_rate(db, CC, None, *WINDOW)
    assert figure == pytest.approx(0.8)
    await wipe_analytics(CC)


async def _plant_releases(lines, *, units=None, customer="Hotel Grand"):
    """Pick lines (rep, expected, picked, minute, item) of delivery 27907, the item list's units
    and the delivery's customer."""
    await wipe_analytics(CC)
    await _tenant()
    async with async_session() as db:
        for rep, expected, picked, minute, item in lines:
            db.add(fact(CC, minute, expected, picked, rep=rep, item=item))
        for item, unit in (units or {}).items():
            db.add(AnalyticsLookupValue(
                customer_code=CC, company=None, lookup="item description", key=item,
                attribute="basic_uom", value=unit, valid_from=BEGINNING,
                first_seen_at=BEGINNING, last_seen_at=BEGINNING))
        from tests.test_settled_lookup_company_chunk292 import DELIVERY

        from app.persistence.models.analytics_lookup import AnalyticsLookup
        from app.services.analytics import lookup_store

        db.add(AnalyticsLookup(customer_code=CC, name=DELIVERY.name, description="customers",
                               key_field=DELIVERY.key_field,
                               attributes=lookup_store.to_row(DELIVERY), enabled=True))
        db.add(AnalyticsLookupValue(
            customer_code=CC, company=None, lookup="delivery", key="27907",
            attribute="customer_name", value=customer, valid_from=BEGINNING,
            first_seen_at=BEGINNING, last_seen_at=BEGINNING))
        await db.commit()
        await api.create_settlement(body=SETTLEMENT, backfill=True, customer=CC, db=db)


async def test_r2_releases_figures_cover_every_line_not_the_newest_sample(monkeypatch):
    from app.services.teams import releases_detail

    # the older line is short, the newest is in full; the page lists only the newest line
    await _plant_releases([("BREAD", 10, 8, 0, "item-BREAD"), ("MILK", 10, 10, 30, "item-MILK")],
                          units={"item-BREAD": "EA", "item-MILK": "EA"})
    monkeypatch.setattr(releases_detail, "PAGE", 1)
    monkeypatch.setattr(releases_detail, "MAX_ROWS", 1)
    async with async_session() as db:
        page = await releases_detail.compute(db, CC, now=T0 + timedelta(hours=1))
    volume = page["windows"]["week"]["volume"]
    grand = next(row for row in volume if row["customer"] == "Hotel Grand")
    assert grand["fillRate"] == pytest.approx(0.9) and grand["unitsShort"] == {"EA": 2.0}
    await wipe_analytics(CC)


async def test_r2_a_known_line_of_nothing_ordered_counts_as_the_builder_counts_it():
    from app.services.teams import releases_detail

    await _plant_releases([("BREAD", 10, 8, 0, "item-BREAD"), ("NONE", 0, 0, 1, "item-NONE")])
    async with async_session() as db:
        page = await releases_detail.compute(db, CC, now=T0 + timedelta(hours=1))
        report = await fill_rate.read_in(db, CC, start=T0 - timedelta(days=1),
                                         end=T0 + timedelta(hours=1))
    volume = page["windows"]["week"]["volume"]
    assert volume[0]["fillRate"] == pytest.approx(report.fill_rate) == pytest.approx(0.9)
    await wipe_analytics(CC)


async def test_r3_chronic_items_never_net_an_over_pick_against_a_shortage(monkeypatch):
    from app.services.teams import releases_detail

    monkeypatch.setattr(releases_detail, "MIN_ITEM_RELEASES", 2)
    # salt: picked short by 2 and over by 2 on separate lines, empty twice so it is chronic
    lines = [("S1", 10, 8, 0, "item-SALT"), ("S2", 10, 12, 1, "item-SALT"),
             ("S3", 10, 0, 2, "item-SALT"), ("S4", 10, 0, 3, "item-SALT")]
    await _plant_releases(lines, units={"item-SALT": "EA"})
    async with async_session() as db:
        page = await releases_detail.compute(db, CC, now=T0 + timedelta(hours=1))
    items = page["windows"]["week"]["items"]
    salt = next(item for item in items if item["item"] == "item-SALT")
    assert salt["unitsShort"] == {"EA": 22.0}
    await wipe_analytics(CC)


async def test_r5_a_watch_between_the_old_and_the_new_figure_now_fires(monkeypatch):
    """A watch "tell me when Brighton drops below 90%": the old netted figure (97.6%) stayed
    above it, the builder's figure (76.7%) is below it, so the watch fires on the true figure."""
    from types import SimpleNamespace
    import uuid

    from sqlalchemy import delete

    from app.persistence.models.tenant_company import TenantCompany
    from app.services.teams import home_snapshot
    from app.services.teams.sites import company_reader
    from app.services.watchlist import runner
    from tests.company_fixtures import enabled_company

    monkeypatch.setattr(home_snapshot, "datetime", _Frozen)
    await wipe_analytics(CC)
    await _tenant()
    async with async_session() as db:
        await db.execute(delete(TenantCompany).where(TenantCompany.customer_code == CC))
        db.add(enabled_company(CC, "701"))
        for at, (rep, expected, picked) in enumerate(
                [("MILK", 10, 12), ("BREAD", 10, 8), ("CHEESE", 1, 1)]):
            line = fact(CC, at, expected, picked, rep=rep, item=f"item-{rep}")
            line.company = "701"
            if rep == "CHEESE":
                line.attributes = {**line.attributes, "QuantityPicked": "0.5"}
            db.add(line)
        await db.commit()
        await api.create_settlement(body=SETTLEMENT, backfill=True, customer=CC, db=db)
    async with async_session() as db, company_reader(db, CC, site=BRIGHTON) as reader:
        await home_snapshot.compute(reader, CC, BRIGHTON)
    watch = SimpleNamespace(id=uuid.uuid4(), entity_ref={"site_id": "BRI"},
                            alert={"rule": "below", "level": 0.9}, last_status=None)
    assessed = runner.assess_measures(CC, [watch], company="701")[watch.id]
    assert assessed.status == "below" and assessed.value["fill_rate"] == pytest.approx(
        EXPECTED_FILL)
    async with async_session() as db:
        await db.execute(delete(TenantCompany).where(TenantCompany.customer_code == CC))
        await db.commit()
    await wipe_analytics(CC)


# ---- Codex's second review of chunk 420 ----

async def test_r6_a_cut_read_keeps_every_delivery_and_customer_and_their_counts(monkeypatch):
    from app.services.teams import releases_detail

    # one delivery: the older line short, the newest in full; the page lists only the newest
    await _plant_releases([("BREAD", 10, 8, 0, "item-BREAD"), ("MILK", 10, 10, 30, "item-MILK")],
                          units={"item-BREAD": "EA", "item-MILK": "EA"})
    monkeypatch.setattr(releases_detail, "PAGE", 1)
    monkeypatch.setattr(releases_detail, "MAX_ROWS", 1)
    async with async_session() as db:
        week = (await releases_detail.compute(db, CC, now=T0 + timedelta(hours=1)))["windows"]["week"]
    assert [d["delivery"] for d in week["incomplete"]] == ["27907"]
    row = week["incomplete"][0]
    assert (row["lines"], row["shortLines"], row["partials"], row["unitsShort"]) == (
        2, 1, 1, {"EA": 2.0})
    assert [c["customer"] for c in week["customers"]] == ["Hotel Grand"]
    assert week["volume"][0]["lines"] == 2
    await wipe_analytics(CC)


async def test_r6_a_line_is_counted_for_the_customer_it_was_picked_for():
    from sqlalchemy import update

    from app.services.teams import releases_detail

    await _plant_releases([("BREAD", 10, 8, 0, "item-BREAD"), ("MILK", 10, 10, 30, "item-MILK")],
                          units={"item-BREAD": "EA", "item-MILK": "EA"}, customer="Hotel A")
    change = T0 + timedelta(minutes=15)
    async with async_session() as db:
        await db.execute(update(AnalyticsLookupValue).where(
            AnalyticsLookupValue.customer_code == CC,
            AnalyticsLookupValue.lookup == "delivery").values(valid_to=change))
        db.add(AnalyticsLookupValue(
            customer_code=CC, company=None, lookup="delivery", key="27907",
            attribute="customer_name", value="Hotel B", valid_from=change,
            first_seen_at=change, last_seen_at=change))
        await db.commit()
    async with async_session() as db:
        week = (await releases_detail.compute(db, CC, now=T0 + timedelta(hours=1)))["windows"]["week"]
    by_customer = {c["customer"]: c for c in week["volume"]}
    # the short bread was picked for Hotel A, the full milk for Hotel B
    assert by_customer["Hotel A"]["unitsShort"] == {"EA": 2.0}
    assert by_customer["Hotel B"]["unitsShort"] == {} and by_customer["Hotel B"]["fillRate"] == 1.0
    await wipe_analytics(CC)


async def test_r6_an_edited_rule_withholds_every_releases_figure():
    from sqlalchemy import update

    from app.persistence.models.analytics_settlement import AnalyticsSettlement
    from app.services.teams import releases_detail
    from tests import test_fill_rate_report_chunk410 as chunk410

    await _plant_releases([("BREAD", 10, 8, 0, "item-BREAD")], units={"item-BREAD": "EA"})
    async with async_session() as db:
        await db.execute(update(AnalyticsSettlement).where(
            AnalyticsSettlement.customer_code == CC).values(
                definition=chunk410._with_value("picked", statuses=[])))
        await db.commit()
    async with async_session() as db:
        week = (await releases_detail.compute(db, CC, now=T0 + timedelta(hours=1)))["windows"]["week"]
    for row in [*week["incomplete"], *week["customers"], *week["volume"]]:
        assert row["unitsShort"] is None and row.get("fillRate") is None
    await wipe_analytics(CC)


# ---- Codex's third review of chunk 420 ----

async def test_r7_the_tiles_count_every_line_and_say_when_the_feed_is_a_sample(monkeypatch):
    from app.services.teams import releases_detail

    await _plant_releases([("BREAD", 10, 8, 0, "item-BREAD"), ("MILK", 10, 10, 30, "item-MILK")])
    monkeypatch.setattr(releases_detail, "PAGE", 1)
    monkeypatch.setattr(releases_detail, "MAX_ROWS", 1)
    async with async_session() as db:
        week = (await releases_detail.compute(db, CC, now=T0 + timedelta(hours=1)))["windows"]["week"]
    assert week["tiles"]["lines"] == 2 and week["split"]["total"] == 2
    assert week["split"]["partial"] == 1 and week["tiles"]["sampled"] is True
    await wipe_analytics(CC)


async def test_r7_a_delivery_of_unassessed_lines_is_never_called_complete():
    from app.services.teams import releases_detail

    unknown = fact(CC, 0, 10, 10, rep="ODD", item="item-ODD")
    unknown.attributes = {k: v for k, v in unknown.attributes.items() if k != "ExpectedQuantity"}
    await wipe_analytics(CC)
    await _tenant()
    async with async_session() as db:
        db.add(unknown)
        await db.commit()
        await api.create_settlement(body=SETTLEMENT, backfill=True, customer=CC, db=db)
        week = (await releases_detail.compute(db, CC, now=T0 + timedelta(hours=1)))["windows"]["week"]
    assert week["tiles"]["deliveries_unassessed"] == 1 and week["split"]["unassessed"] == 1
    await wipe_analytics(CC)


async def test_r7_an_incomplete_delivery_names_the_customer_whose_line_was_short():
    from sqlalchemy import update

    from app.services.teams import releases_detail

    await _plant_releases([("BREAD", 10, 8, 0, "item-BREAD"), ("MILK", 10, 10, 30, "item-MILK")],
                          customer="Hotel A")
    change = T0 + timedelta(minutes=15)
    async with async_session() as db:
        await db.execute(update(AnalyticsLookupValue).where(
            AnalyticsLookupValue.customer_code == CC,
            AnalyticsLookupValue.lookup == "delivery").values(valid_to=change))
        db.add(AnalyticsLookupValue(
            customer_code=CC, company=None, lookup="delivery", key="27907",
            attribute="customer_name", value="Hotel B", valid_from=change,
            first_seen_at=change, last_seen_at=change))
        await db.commit()
    async with async_session() as db:
        week = (await releases_detail.compute(db, CC, now=T0 + timedelta(hours=1)))["windows"]["week"]
    assert week["incomplete"][0]["customer"] == "Hotel A"
    await wipe_analytics(CC)


# ---- Codex's fourth review of chunk 420 ----

@pytest.mark.parametrize("stored, expected_last", [
    ("2026-09-18T09:20:00+00:00", "2026-09-18T09:20:00+00:00"),   # a valid finish time
    (None, None),                                                  # none: the event time
    ("2026-09-18T09:20junk", None),                                # malformed: the event time
])
async def test_r8_the_latest_finish_time_never_fails_on_a_malformed_value(stored, expected_last):
    from sqlalchemy import select, update

    from app.persistence.models.analytics_settlement import AnalyticsSettledRow
    from app.services.analytics import settle_reads

    await _plant_releases([("BREAD", 10, 8, 0, "item-BREAD")])
    async with async_session() as db:
        row = (await db.execute(select(AnalyticsSettledRow).where(
            AnalyticsSettledRow.customer_code == CC))).scalar_one()
        attributes = {k: v for k, v in row.attributes.items() if k != "picked"}
        if stored is not None:
            attributes["picked"] = stored
        await db.execute(update(AnalyticsSettledRow).where(AnalyticsSettledRow.id == row.id)
                         .values(attributes=attributes))
        await db.commit()
        event_time = row.event_time
        read = await settle_reads.grouped_at(
            db, CC, "pick_release", group_by=["is_short"], lookup="item description",
            attribute="basic_uom", key_field="item_number", start=WINDOW[0], end=WINDOW[1],
            latest="picked")
    last = datetime.fromisoformat(read["rows"][0]["last_at"])
    assert last == (datetime.fromisoformat(expected_last) if expected_last else event_time)
    await wipe_analytics(CC)


async def test_r8_a_cut_read_is_marked_even_when_the_rule_is_refused(monkeypatch):
    from sqlalchemy import update

    from app.persistence.models.analytics_settlement import AnalyticsSettlement
    from app.services.teams import releases_detail
    from tests import test_fill_rate_report_chunk410 as chunk410

    await _plant_releases([("BREAD", 10, 8, 0, "item-BREAD"), ("MILK", 10, 10, 30, "item-MILK")])
    async with async_session() as db:
        await db.execute(update(AnalyticsSettlement).where(
            AnalyticsSettlement.customer_code == CC).values(
                definition=chunk410._with_value("picked", statuses=[])))
        await db.commit()
    monkeypatch.setattr(releases_detail, "PAGE", 1)
    monkeypatch.setattr(releases_detail, "MAX_ROWS", 1)
    async with async_session() as db:
        week = (await releases_detail.compute(db, CC, now=T0 + timedelta(hours=1)))["windows"]["week"]
    assert week["tiles"]["sampled"] is True
    await wipe_analytics(CC)


# ---- Codex's fifth review of chunk 420 ----

async def test_r9_today_is_marked_sampled_when_its_24_hour_chart_lost_a_line(monkeypatch):
    from app.services.teams import releases_detail

    # yesterday 18:44 and 22:44 local, and today: a cap of two keeps today's and 22:44, so
    # today's own lines are all listed but its rolling 24-hour chart lost 18:44
    await _plant_releases([("Y1", 10, 10, -720, "item-A"), ("Y2", 10, 10, -480, "item-B"),
                           ("T1", 10, 10, 0, "item-C")])
    monkeypatch.setattr(releases_detail, "PAGE", 1)
    monkeypatch.setattr(releases_detail, "MAX_ROWS", 2)
    async with async_session() as db:
        page = await releases_detail.compute(db, CC, now=T0 + timedelta(hours=1))
    assert page["windows"]["today"]["tiles"]["sampled"] is True
    await wipe_analytics(CC)


def test_r9_the_baseline_never_counts_an_unassessed_line_as_exact():
    from app.services.teams import releases_stats as rs

    hour = "2026-09-18T06:00:00+01:00"
    # two lines with no expected quantity: neither short nor in full nor over
    buckets = rs.merge_hour_buckets([{"dimensions": [hour], "rows": 2, "is_short": "0"}], [], [],
                                    [])
    base = rs.baseline_whole_days(buckets, 1)
    assert base["exact"] == 0 and base["unassessed"] == 2


async def test_r10_a_line_of_nothing_ordered_is_exact_in_the_window_and_its_baseline():
    from app.services.teams import releases_detail

    # a line of 0 ordered, 0 picked yesterday (the baseline) and the same today
    await _plant_releases([("NONE-Y", 0, 0, -1440, "item-N"), ("NONE-T", 0, 0, 0, "item-N")])
    async with async_session() as db:
        today = (await releases_detail.compute(db, CC, now=T0 + timedelta(hours=1)))["windows"]["today"]
    assert today["split"]["zeroPick"] == 0 and today["split"]["exact"] == 1
    assert today["split_base"]["zeroPick"] == 0 and today["split_base"]["exact"] > 0
    await wipe_analytics(CC)
