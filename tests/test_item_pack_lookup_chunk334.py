"""Chunk 334: every logspace that names its items also learns each item's pack.

The stock agent judges a count gap by its size in the item's own unit (edge Issues severity
program, owner 14 Dec 2026). The basic unit is already learned by the "item description" lookup;
what a case holds is told only by the pick-line details call, so a data migration declares an
"item pack" lookup for every logspace that has item descriptions, and the backfill fills it.
"""

from __future__ import annotations

import importlib.util
from datetime import datetime, timezone
from pathlib import Path

import pytest
from sqlalchemy import delete, select

from app.config.database import async_session
from app.persistence.models.analytics_lookup import AnalyticsLookup
from app.services.analytics import lookup as lk
from app.services.analytics import lookup_store

NAMED = "chunk334-named"
UNNAMED = "chunk334-unnamed"


def _load_migration():
    path = next(Path("alembic/versions").glob("*_item_pack_lookup.py"))
    spec = importlib.util.spec_from_file_location("chunk334_migration", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


async def _wipe() -> None:
    async with async_session() as s:
        await s.execute(delete(AnalyticsLookup).where(AnalyticsLookup.customer_code.in_([NAMED, UNNAMED])))
        await s.commit()


@pytest.fixture(autouse=True)
async def _logspaces():
    await _wipe()
    async with async_session() as s:
        s.add(AnalyticsLookup(customer_code=NAMED, name="item description", key_field="item_number",
                              attributes=[], created_by="test"))
        s.add(AnalyticsLookup(customer_code=UNNAMED, name="delivery", key_field="delivery_number",
                              attributes=[], created_by="test"))
        await s.commit()
    yield
    await _wipe()


async def _declare() -> int:
    migration = _load_migration()
    async with async_session() as s:
        made = await s.run_sync(lambda sync: migration.declare_item_pack(sync.connection()))
        await s.commit()
    return made


async def test_a_logspace_that_names_its_items_gets_the_item_pack_lookup():
    await _declare()
    async with async_session() as s:
        packs = (await lookup_store.load(s, NAMED)).get("item pack")
        unnamed = (await lookup_store.load(s, UNNAMED)).get("item pack")
    assert packs is not None and packs.key_field == "item_number"
    assert sorted(a.name for a in packs.attributes) == ["alt_uom", "conversion_factor", "pack"]
    assert list(packs.sources_by_method()) == ["GetPickLineExtraDetails"]
    assert unnamed is None


async def test_declaring_twice_adds_nothing_and_keeps_an_edited_declaration():
    assert await _declare() == 1
    async with async_session() as s:
        row = (await s.execute(select(AnalyticsLookup).where(
            AnalyticsLookup.customer_code == NAMED, AnalyticsLookup.name == "item pack"))).scalar_one()
        row.enabled = False
        await s.commit()
    assert await _declare() == 0
    async with async_session() as s:
        assert (await lookup_store.load(s, NAMED, enabled_only=False))["item pack"] is not None
        assert "item pack" not in await lookup_store.load(s, NAMED)


async def test_a_pick_line_teaches_the_pack_of_its_item_and_a_new_box_size_wins():
    await _declare()
    async with async_session() as s:
        packs = (await lookup_store.load(s, NAMED))["item pack"]
    line = {"method": "GetPickLineExtraDetails", "item_number": "104568", "company": "915",
            "event_time": datetime(2026, 12, 1, tzinfo=timezone.utc),
            "attributes": {"resp.AltUOM": "CS", "resp.ConversionFactor": "15.000000000",
                           "resp.PackDescription": "ARTICHOKE GLOBE [CS=BOX 15EACH]"}}
    seen = {(o.attribute, o.value) for o in lk.harvest([line], [packs])}
    assert seen == {("alt_uom", "CS"), ("conversion_factor", "15.000000000"),
                    ("pack", "ARTICHOKE GLOBE [CS=BOX 15EACH]")}
    assert {a.on_conflict for a in packs.attributes} == {"latest_wins"}
