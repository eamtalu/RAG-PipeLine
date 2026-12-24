"""Chunk 425: the server command that maps a definition to its builder for data spaces.

Owner, 23 Dec 2026: publishing the release's figures needs a command for mappings, not Python.
`business_dictionary.py map <key> <version> <space>... --as <object id>` finds the one builder
source that computes the definition (recording it once), then drafts, approves and publishes a
mapping for each data space, for every site, precedence 1. Run again, it changes nothing.
Every space is checked before any is changed (Codex P14): no grant, a blocked mapping, another
source or the builder on its own terms stops the run, and nothing is written anywhere.

Example: `map fill_rate 2 acme acme-test --as <owner>` -> fill rate version 2 is served from the
fill-rate builder in both spaces; a person without a Data Publisher grant changes nothing.

The tests use a builder and adapters of their own, so no shared source is ever touched.
"""

from dataclasses import replace
from datetime import datetime, timezone

import pytest
from sqlalchemy import delete, func, select

from app.config.database import async_session
from app.persistence.models.business_dictionary import (
    DictionaryMapping,
    DictionaryMetric,
    DictionaryRoleGrant,
    DictionarySource,
    DictionaryTerm,
)
from app.services.business_dictionary import mappings
from app.services.business_dictionary import metrics as dictionary
from app.services.business_dictionary.metrics import DictionaryError, MetricDraft, NotAPublisher

KEY = "test_fill_425"
SPACES = ["dict425a", "dict425b"]
OWNER, STRANGER = "owner-425", "stranger-425"
NOW = datetime(2026, 12, 23, 23, 30, tzinfo=timezone.utc)
BUILDER, ADAPTER, OTHER = "test_builder.425", "test:builder425", "test:vendor425"
SOURCE = "test_builder425"
SOURCES = [SOURCE, "vendor_425"]
METRIC = MetricDraft(key=KEY, name="Fill rate 425", counts="share of each line filled",
                     grain="pick line", window="event time", missing_data="left out",
                     unit="share", builder=BUILDER, output="fill_rate",
                     aliases=("fill rate 425",))


@pytest.fixture(autouse=True)
def test_builder(monkeypatch):
    """A builder of the tests' own and its adapter, plus a vendor adapter for "another source"."""
    from app.services import source_adapters
    from app.services.business_dictionary import metrics

    fill = source_adapters.ADAPTERS["report_builder:fill_rate"]
    monkeypatch.setattr(metrics, "BUILDERS", {**metrics.BUILDERS, BUILDER: ("fill_rate",)})
    monkeypatch.setattr(source_adapters, "ADAPTERS", {
        **source_adapters.ADAPTERS, ADAPTER: replace(fill, name=ADAPTER, computes=BUILDER),
        OTHER: replace(fill, name=OTHER, computes=BUILDER)})
    monkeypatch.setattr(source_adapters, "ADAPTER_KINDS", {
        **source_adapters.ADAPTER_KINDS, ADAPTER: ("builder",), OTHER: ("api",)})
    monkeypatch.setattr(source_adapters, "ADAPTER_OUTPUTS", {
        **source_adapters.ADAPTER_OUTPUTS, ADAPTER: ("fill_rate",), OTHER: ("fill_rate",)})


async def _wipe() -> None:
    async with async_session() as db:
        await db.execute(delete(DictionaryMapping).where(DictionaryMapping.metric_key == KEY))
        await db.execute(delete(DictionarySource).where(DictionarySource.source_key.in_(SOURCES)))
        await db.execute(delete(DictionaryTerm).where(DictionaryTerm.metric_key == KEY))
        await db.execute(delete(DictionaryMetric).where(DictionaryMetric.metric_key == KEY))
        await db.execute(delete(DictionaryRoleGrant).where(
            DictionaryRoleGrant.principal.in_([OWNER, STRANGER])))
        await db.commit()


@pytest.fixture
async def published_metric(test_builder):
    await _wipe()
    await dictionary.grant_publisher(OWNER, scope="*", granted_by="server operator", now=NOW)
    await dictionary.create_draft(METRIC, by=OWNER, now=NOW)
    await dictionary.approve(KEY, 1, by=OWNER, now=NOW)
    await dictionary.publish(KEY, 1, by=OWNER, now=NOW)
    yield
    await _wipe()


async def _mappings() -> list[DictionaryMapping]:
    async with async_session() as db:
        return list((await db.execute(select(DictionaryMapping).where(
            DictionaryMapping.metric_key == KEY).order_by(
            DictionaryMapping.customer_code, DictionaryMapping.version))).scalars())


async def _sources() -> list[str]:
    async with async_session() as db:
        return sorted((await db.execute(select(DictionarySource.source_key).where(
            DictionarySource.source_key.in_(SOURCES)))).scalars())


async def _other_source_mapping(space: str, **terms) -> None:
    await mappings.add_source("vendor_425", kind="api", adapter=OTHER, description="a vendor",
                              by=OWNER, now=NOW)
    version = await mappings.create_draft(mappings.MappingDraft(
        metric_key=KEY, source_key="vendor_425", customer_code=space, precedence=1, **terms),
        by=OWNER, now=NOW)
    await mappings.approve(space, KEY, "vendor_425", version, by=OWNER, now=NOW)
    await mappings.publish(space, KEY, "vendor_425", version, by=OWNER, now=NOW)


async def test_a_definition_is_mapped_to_its_builder_for_each_space(published_metric):
    lines = await mappings.map_to_builder(KEY, 1, SPACES, by=OWNER, now=NOW)
    rows = await _mappings()
    assert [(r.customer_code, r.source_key, r.status, r.metric_version, r.precedence, r.sites)
            for r in rows] == [("dict425a", SOURCE, "published", 1, 1, None),
                               ("dict425b", SOURCE, "published", 1, 1, None)]
    assert lines == [f"{KEY} v1 in {space}: published from {SOURCE}" for space in SPACES]
    [view] = await mappings.published_views("dict425a", KEY)
    assert (view.adapter, view.metric_version) == (ADAPTER, 1)


async def test_run_again_it_changes_nothing(published_metric):
    await mappings.map_to_builder(KEY, 1, SPACES, by=OWNER, now=NOW)
    lines = await mappings.map_to_builder(KEY, 1, SPACES, by=OWNER, now=NOW)
    assert all(line.endswith("already published") for line in lines), lines
    assert len(await _mappings()) == 2


async def test_someone_without_a_grant_changes_nothing(published_metric):
    with pytest.raises(NotAPublisher):
        await mappings.map_to_builder(KEY, 1, SPACES, by=STRANGER, now=NOW)
    assert await _mappings() == [] and await _sources() == []


async def test_a_grant_for_one_space_only_changes_no_space(published_metric):
    """Codex P14: the grant is checked for every space before the source or any mapping."""
    await dictionary.grant_publisher(STRANGER, scope=SPACES[0], granted_by="server operator",
                                     now=NOW)
    with pytest.raises(NotAPublisher):
        await mappings.map_to_builder(KEY, 1, SPACES, by=STRANGER, now=NOW)
    assert await _mappings() == [] and await _sources() == []


async def test_a_draft_definition_is_not_mapped(published_metric):
    await dictionary.create_draft(replace(METRIC, name="Fill rate 425b"), by=OWNER, now=NOW)
    with pytest.raises(DictionaryError, match="draft"):
        await mappings.map_to_builder(KEY, 2, SPACES, by=OWNER, now=NOW)
    assert await _mappings() == [] and await _sources() == []


async def test_an_approved_next_version_is_staged_beside_the_served_one(published_metric):
    """Mapping v2 while v1 is served stages v2's mapping and keeps v1's, so publishing v2 later
    has no gap in coverage (docs/business-dictionary.md)."""
    await mappings.map_to_builder(KEY, 1, SPACES[:1], by=OWNER, now=NOW)
    await dictionary.create_draft(replace(METRIC, name="Fill rate 425b"), by=OWNER, now=NOW)
    await dictionary.approve(KEY, 2, by=OWNER, now=NOW)
    await mappings.map_to_builder(KEY, 2, SPACES[:1], by=OWNER, now=NOW)
    assert sorted((r.metric_version, r.status) for r in await _mappings()) == [
        (1, "published"), (2, "published")]


async def test_a_mapping_left_as_a_draft_is_finished_not_duplicated(published_metric):
    """A run cut short after its draft (the server stopped) is finished by the next run."""
    source = await mappings.builder_source(KEY, 1, by=OWNER, now=NOW)
    await mappings.create_draft(mappings.MappingDraft(metric_key=KEY, source_key=source,
                                                      customer_code="dict425a", precedence=1),
                                by=OWNER, now=NOW, metric_version=1)
    await mappings.map_to_builder(KEY, 1, ["dict425a"], by=OWNER, now=NOW)
    async with async_session() as db:
        count = await db.scalar(select(func.count()).select_from(DictionaryMapping).where(
            DictionaryMapping.metric_key == KEY))
    assert count == 1
    [row] = await _mappings()
    assert row.status == "published"


async def test_a_blocked_mapping_stays_blocked(published_metric):
    """Codex P14: rerunning map after a block must never publish a fresh mapping to that builder."""
    await mappings.map_to_builder(KEY, 1, SPACES[:1], by=OWNER, now=NOW)
    await mappings.block(SPACES[0], KEY, SOURCE, 1, reason="contract check failed", by=OWNER,
                         now=NOW)
    with pytest.raises(DictionaryError, match="blocked"):
        await mappings.map_to_builder(KEY, 1, SPACES[:1], by=OWNER, now=NOW)
    assert [(r.version, r.status) for r in await _mappings()] == [(1, "blocked")]


async def test_a_space_mapped_from_another_source_stops_the_whole_run(published_metric):
    """Codex P14: an all-sites precedence 1 mapping beside another source's would clash, so the
    space is left to a person, and no other space is changed either."""
    await _other_source_mapping(SPACES[1])
    with pytest.raises(DictionaryError, match="vendor_425"):
        await mappings.map_to_builder(KEY, 1, SPACES, by=OWNER, now=NOW)
    assert [(r.customer_code, r.source_key) for r in await _mappings()] == [
        (SPACES[1], "vendor_425")]
    assert await _sources() == ["vendor_425"]


async def test_the_builder_on_its_own_terms_is_left_to_a_person(published_metric):
    """Codex P14: a Brighton-only mapping of the builder is not the command's all-sites one."""
    source = await mappings.builder_source(KEY, 1, by=OWNER, now=NOW)
    await mappings.create_draft(mappings.MappingDraft(
        metric_key=KEY, source_key=source, customer_code=SPACES[0], precedence=1,
        sites=("BRI",)), by=OWNER, now=NOW)
    with pytest.raises(DictionaryError, match="own sites"):
        await mappings.map_to_builder(KEY, 1, SPACES[:1], by=OWNER, now=NOW)
    assert [(r.status, r.sites) for r in await _mappings()] == [("draft", ["BRI"])]


async def test_a_source_key_held_by_another_adapter_is_refused(published_metric):
    """Codex P14: the generated key naming another adapter would map the wrong read."""
    async with async_session() as db:
        db.add(DictionarySource(source_key=SOURCE, kind="api", adapter=OTHER,
                                description="a vendor", created_by=OWNER, created_at=NOW))
        await db.commit()
    with pytest.raises(DictionaryError, match="already names adapter"):
        await mappings.map_to_builder(KEY, 1, SPACES, by=OWNER, now=NOW)
    assert await _mappings() == []


async def test_a_space_named_twice_is_refused(published_metric):
    """Codex P15: two plans for one space would publish twice, the second retiring the first."""
    with pytest.raises(DictionaryError, match="twice"):
        await mappings.map_to_builder(KEY, 1, [SPACES[0], SPACES[0]], by=OWNER, now=NOW)
    assert await _mappings() == [] and await _sources() == []


async def test_a_clash_made_after_the_check_is_caught_at_publish(published_metric, monkeypatch):
    """Codex P15: another publisher maps the space from a vendor between map's check and its
    publish; the recheck under the publish lock refuses, so no ambiguous pair is served."""
    approve = mappings.approve

    async def approve_then_clash(customer_code, metric_key, source_key, *args, **kwargs):
        await approve(customer_code, metric_key, source_key, *args, **kwargs)
        if source_key == SOURCE:  # the vendor's own approval inside the clash runs as usual
            await _other_source_mapping(customer_code)

    monkeypatch.setattr(mappings, "approve", approve_then_clash)
    with pytest.raises(DictionaryError, match="vendor_425"):
        await mappings.map_to_builder(KEY, 1, SPACES[:1], by=OWNER, now=NOW)
    assert sorted((r.source_key, r.status) for r in await _mappings()) == [
        (SOURCE, "approved"), ("vendor_425", "published")]


async def test_a_source_recorded_meanwhile_for_another_adapter_is_refused(published_metric,
                                                                           monkeypatch):
    """Codex P15: if the key is taken for another adapter while map records it, map refuses
    instead of returning a key that reads the wrong source."""
    async def taken_meanwhile(source_key, **kwargs):
        async with async_session() as db:
            db.add(DictionarySource(source_key=source_key, kind="api", adapter=OTHER,
                                    description="a vendor", created_by=OWNER, created_at=NOW))
            await db.commit()

    monkeypatch.setattr(mappings, "add_source", taken_meanwhile)
    with pytest.raises(DictionaryError, match="names adapter"):
        await mappings.map_to_builder(KEY, 1, SPACES, by=OWNER, now=NOW)
    assert await _mappings() == []


async def test_publish_never_serves_two_overlapping_mappings_at_one_precedence(published_metric):
    """Codex P16: the rule lives in every publish, not only map's, so a vendor mapping published
    after the builder's at the same precedence for the same sites is refused; the resolver
    would refuse such a pair anyway (ambiguous_precedence)."""
    await mappings.map_to_builder(KEY, 1, SPACES[:1], by=OWNER, now=NOW)
    with pytest.raises(DictionaryError, match="precedence 1"):
        await _other_source_mapping(SPACES[0])
    assert sorted((r.source_key, r.status) for r in await _mappings()) == [
        (SOURCE, "published"), ("vendor_425", "approved")]


async def test_equal_precedence_for_separate_sites_or_periods_is_served(published_metric):
    """Two sources at one precedence that never cover the same site and day are not ambiguous."""
    source = await mappings.builder_source(KEY, 1, by=OWNER, now=NOW)
    for src, sites in ((source, ("BRI",)), ):
        version = await mappings.create_draft(mappings.MappingDraft(
            metric_key=KEY, source_key=src, customer_code=SPACES[0], precedence=1, sites=sites),
            by=OWNER, now=NOW)
        await mappings.approve(SPACES[0], KEY, src, version, by=OWNER, now=NOW)
        await mappings.publish(SPACES[0], KEY, src, version, by=OWNER, now=NOW)
    await _other_source_mapping(SPACES[0], sites=("LON",))
    assert sorted((r.source_key, r.status) for r in await _mappings()) == [
        (SOURCE, "published"), ("vendor_425", "published")]


async def test_a_block_made_during_map_is_respected(published_metric, monkeypatch):
    """Codex P16: block takes the same lock as publish, so a builder mapping blocked after map's
    plan is seen by the recheck and map publishes nothing beside it."""
    source = await mappings.builder_source(KEY, 1, by=OWNER, now=NOW)
    old = await mappings.create_draft(mappings.MappingDraft(
        metric_key=KEY, source_key=source, customer_code=SPACES[0], precedence=1),
        by=OWNER, now=NOW, metric_version=1)
    await mappings.approve(SPACES[0], KEY, source, old, by=OWNER, now=NOW)
    approve = mappings.approve

    async def approve_then_block(customer_code, metric_key, source_key, version, **kwargs):
        await approve(customer_code, metric_key, source_key, version, **kwargs)
        await mappings.block(customer_code, metric_key, source_key, old,
                             reason="contract check failed", by=OWNER, now=NOW)

    # a second draft makes map approve a newer version while the older one gets blocked
    await mappings.create_draft(mappings.MappingDraft(
        metric_key=KEY, source_key=source, customer_code=SPACES[0], precedence=1),
        by=OWNER, now=NOW, metric_version=1)
    monkeypatch.setattr(mappings, "approve", approve_then_block)
    with pytest.raises(DictionaryError, match="blocked"):
        await mappings.map_to_builder(KEY, 1, SPACES[:1], by=OWNER, now=NOW)
    assert "published" not in {r.status for r in await _mappings()}


async def _until_lock_waits(count: int) -> None:
    """Wait until PostgreSQL shows this many sessions waiting on a lock (Codex P18: fixed sleeps
    could pass on a slow machine without the two transactions ever queuing)."""
    import asyncio
    from sqlalchemy import text

    for _ in range(200):
        async with async_session() as db:
            waiting = await db.scalar(text(
                "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() "
                "AND wait_event_type = 'Lock'"))
        if waiting >= count:
            return
        await asyncio.sleep(0.05)
    raise AssertionError(f"{count} lock waits never appeared")


async def test_publishing_a_replacement_and_blocking_the_current_one_never_deadlock(
        published_metric):
    """Codex P17: publish and block take the version lock before any mapping row. Held here:
    the replacement's publish queues first, then the block of the current mapping; released,
    both finish, where row-first locking made PostgreSQL abort one as a deadlock."""
    import asyncio

    await mappings.map_to_builder(KEY, 1, SPACES[:1], by=OWNER, now=NOW)
    source = await mappings.builder_source(KEY, 1, by=OWNER, now=NOW)
    replacement = await mappings.create_draft(mappings.MappingDraft(
        metric_key=KEY, source_key=source, customer_code=SPACES[0], precedence=1),
        by=OWNER, now=NOW, metric_version=1)
    await mappings.approve(SPACES[0], KEY, source, replacement, by=OWNER, now=NOW)
    async with async_session() as holder:
        await holder.execute(select(DictionaryMetric.version).where(
            DictionaryMetric.metric_key == KEY, DictionaryMetric.version == 1).with_for_update())
        publishing = asyncio.create_task(mappings.publish(
            SPACES[0], KEY, source, replacement, by=OWNER, now=NOW))
        await _until_lock_waits(1)
        blocking = asyncio.create_task(mappings.block(
            SPACES[0], KEY, source, 1, reason="contract check failed", by=OWNER, now=NOW))
        await _until_lock_waits(2)
        await holder.rollback()
    await asyncio.wait_for(asyncio.gather(publishing, blocking), timeout=20)
    assert sorted((r.version, r.status) for r in await _mappings()) == [
        (1, "blocked"), (replacement, "published")]


def test_the_script_reads_the_map_and_list_commands():
    import sys
    from pathlib import Path

    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
    from business_dictionary import parse

    args = parse(["map", "fill_rate", "2", "acme", "acme-test", "--as", "u-1"])
    assert (args.command, args.key, args.version, args.spaces, args.as_) == (
        "map", "fill_rate", 2, ["acme", "acme-test"], "u-1")
    assert parse(["list", "--customer", "acme"]).customer == "acme"
    assert parse(["list"]).customer is None
