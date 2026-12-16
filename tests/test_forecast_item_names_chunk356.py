"""Chunk 356 (owner, 16 Dec 2026): the Forecast page's items carry their description and unit.

A supervisor knows an item by its name, not its number, and a forecast of 2,603 means nothing
without its unit. The names and units are the ones Stock Check reads, per company, because an item
number is a company's own; an item the lookups do not know has neither, never a guess.
"""
from app.services.advisories.agents import stock as stock_agent
from app.config.database import async_session
from app.services.teams import forecast_detail
from tests.test_forecast_detail_chunk208 import CC, _plant_and_run, clean, frozen_clock  # noqa: F401


def test_each_item_gets_its_own_companys_name_and_unit_and_an_unknown_one_none():
    items = [{"item_number": "102009", "volume_28d": "12810"}, {"item_number": "999", "volume_28d": "4"}]
    named = forecast_detail.with_names(items, {"102009": "SAMPLE COURGETTE"}, {("701", "102009"): "KG", ("702", "999"): "EA"}, "701")
    assert named == [{"item_number": "102009", "volume_28d": "12810", "name": "SAMPLE COURGETTE", "unit": "KG"},
                     {"item_number": "999", "volume_28d": "4", "name": None, "unit": None}]


async def test_the_row_carries_the_names_and_units_the_lookups_know(monkeypatch):
    await _plant_and_run()
    seen = {}

    async def descriptions_of(db, customer_code, items, at):
        seen["items"] = set(items)
        first = sorted(items)[0]
        return {first: "SAMPLE ITEM ONE"}

    async def units_of(db, customer_code, counts, at):
        seen["companies"] = {c["company"] for c in counts}
        return {(c["company"], c["item"]): "CS" for c in counts}

    monkeypatch.setattr(stock_agent, "descriptions_of", descriptions_of)
    monkeypatch.setattr(stock_agent, "units_of", units_of)
    async with async_session() as db:
        row = await forecast_detail.compute(db, CC)
    items = row["items"]
    assert items and seen["items"] == {i["item_number"] for i in items}
    assert seen["companies"] == {None}  # a plain session reads no company: the lookups get none
    assert all(i["unit"] == "CS" for i in items)
    assert [i["name"] for i in items if i["name"]] == ["SAMPLE ITEM ONE"]


async def test_a_lookup_that_fails_leaves_the_items_without_names_and_the_page_whole(monkeypatch):
    await _plant_and_run()

    async def broken(*_args, **_kwargs):
        raise RuntimeError("the lookup read failed")

    monkeypatch.setattr(stock_agent, "descriptions_of", broken)
    async with async_session() as db:
        row = await forecast_detail.compute(db, CC)
    assert row["available"] is True and row["items"]
    assert all(i["name"] is None and i["unit"] is None for i in row["items"])
