"""Chunk 346: what the redesigned Stock page needs on its row, with no definition changed.

    zone          every exception, pair and waste row names its location's stock zone, from what
                  a handheld last saw at that warehouse (chunk 348: never from the location lookup,
                  which does not know the warehouse)
    level_totals  how many rows of a count group are high, medium and low, counted before the cut
    late          every late package is listed, not the newest 100
    capabilities  stock cost and the WMS ledger are named as not connected
"""

from app.config.database import async_session
from app.services.teams import stock_page
from app.services.teams.sites import Site
from tests.test_stock_page_chunk344 import _count, _pick, _row, at, facts  # noqa: F401

BRIGHTON = Site("BRI", "Brighton")


async def test_a_row_names_the_zone_a_handheld_saw_at_its_own_location(facts):  # noqa: F811
    queue = (await _row(BRIGHTON))["queue"]
    assert [e["zone"] for e in queue["recording_errors"]] == ["CH"]  # A01B, a handheld saw it there
    assert [e["zone"] for e in queue["shortages"]] == [None]  # K03C, nobody looked
    assert {w["location"]: w["zone"] for w in queue["waste"]} == {"K03C": None, "H01B": None}


async def test_a_count_pair_names_its_zone(facts):  # noqa: F811
    async with async_session() as db:
        db.add_all([_count(at(9, day=12), "L1", "40", "40", item="500", location="A01B", number="530"),
                    _count(at(9, day=13), "L1", "44", "44", item="500", location="A01B", number="535")])
        await db.commit()
    (pair,) = (await _row(BRIGHTON))["investigate"]["tie_out"]["rows"]
    assert pair["zone"] == "CH"


async def test_the_levels_of_a_count_group_are_counted_and_add_up_to_its_total(facts):  # noqa: F811
    row = await _row(BRIGHTON)
    totals = row["level_totals"]
    assert set(totals) == {"shortages", "overages", "posted"}
    for group in totals:
        assert set(totals[group]) == {"high", "medium", "low"}
        assert sum(totals[group].values()) == row["queue_totals"][group]
    (short,) = row["queue"]["shortages"]
    assert totals["shortages"][short["level"]] == 1


async def test_every_late_package_is_listed_past_the_first_hundred(facts):  # noqa: F811
    async with async_session() as db:
        db.add_all([_pick(at(2, day=13), f"LATE{n:03d}", delivery="35777", item="200") for n in range(120)])
        await db.commit()
    row = await _row(BRIGHTON)
    assert row["queue_totals"]["late"] == 121
    assert len(row["queue"]["late"]) == 121


async def test_the_row_says_stock_cost_and_the_ledger_are_not_connected(facts):  # noqa: F811
    assert (await _row(BRIGHTON))["capabilities"] == {"stock_cost": False, "wms_ledger": False}


def test_a_row_too_big_for_the_store_still_says_how_many_of_each_level():
    row = {"queue": {"late": [{"package": "x" * 50}] * 40}, "locations": [], "investigate": {},
           "level_totals": {"shortages": {"high": 30, "medium": 2, "low": 0}}}
    fitted = stock_page.fit(row, max_bytes=500)
    assert len(fitted["queue"]["late"]) == 25 and fitted["level_totals"]["shortages"]["high"] == 30
