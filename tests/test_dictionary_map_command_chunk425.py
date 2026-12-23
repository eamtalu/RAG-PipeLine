"""Chunk 425: the server command that maps a definition to its builder for data spaces.

Owner, 23 Dec 2026: publishing the release's figures needs a command for mappings, not Python.
`business_dictionary.py map <key> <version> <space>... --as <object id>` finds the one builder
source that computes the definition (recording it once), then drafts, approves and publishes a
mapping for each data space, for every site, precedence 1. Run again, it changes nothing.

Example: `map fill_rate 2 acme acme-test --as <owner>` -> fill rate version 2 is served from the
fill-rate builder in both spaces; a person without a Data Publisher grant changes nothing.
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
ADAPTER = "report_builder:fill_rate"
METRIC = MetricDraft(key=KEY, name="Fill rate 425", counts="share of each line filled",
                     grain="pick line", window="event time", missing_data="left out",
                     unit="share", builder="fill_rate.2", output="fill_rate",
                     aliases=("fill rate 425",))


async def _source_of_adapter() -> str | None:
    async with async_session() as db:
        return await db.scalar(select(DictionarySource.source_key).where(
            DictionarySource.adapter == ADAPTER))


async def _wipe(made_source: str | None) -> None:
    async with async_session() as db:
        await db.execute(delete(DictionaryMapping).where(
            DictionaryMapping.customer_code.in_(SPACES)))
        if made_source is not None:
            await db.execute(delete(DictionarySource).where(
                DictionarySource.source_key == made_source))
        await db.execute(delete(DictionaryTerm).where(DictionaryTerm.metric_key == KEY))
        await db.execute(delete(DictionaryMetric).where(DictionaryMetric.metric_key == KEY))
        await db.execute(delete(DictionaryRoleGrant).where(
            DictionaryRoleGrant.principal.in_([OWNER, STRANGER])))
        await db.commit()


@pytest.fixture
async def published_metric():
    """KEY v1 published by the owner; the builder's source is removed afterwards only when this
    test recorded it, so another space's source is never touched."""
    before = await _source_of_adapter()
    await _wipe(None)
    await dictionary.grant_publisher(OWNER, scope="*", granted_by="server operator", now=NOW)
    await dictionary.create_draft(METRIC, by=OWNER, now=NOW)
    await dictionary.approve(KEY, 1, by=OWNER, now=NOW)
    await dictionary.publish(KEY, 1, by=OWNER, now=NOW)
    yield
    after = await _source_of_adapter()
    await _wipe(after if before is None else None)


async def _mappings() -> list[DictionaryMapping]:
    async with async_session() as db:
        return list((await db.execute(select(DictionaryMapping).where(
            DictionaryMapping.customer_code.in_(SPACES)).order_by(
            DictionaryMapping.customer_code, DictionaryMapping.version))).scalars())


async def test_a_definition_is_mapped_to_its_builder_for_each_space(published_metric):
    lines = await mappings.map_to_builder(KEY, 1, SPACES, by=OWNER, now=NOW)
    rows = await _mappings()
    assert [(r.customer_code, r.status, r.metric_version, r.precedence, r.sites) for r in rows] == [
        ("dict425a", "published", 1, 1, None), ("dict425b", "published", 1, 1, None)]
    assert len({r.source_key for r in rows}) == 1
    assert await _source_of_adapter() == rows[0].source_key
    assert lines == [f"{KEY} v1 in {space}: published from {rows[0].source_key}"
                     for space in SPACES]
    # what the resolver reads: one published view per space, from the fill-rate builder
    [view] = await mappings.published_views("dict425a", KEY)
    assert view.adapter == ADAPTER


async def test_run_again_it_changes_nothing(published_metric):
    await mappings.map_to_builder(KEY, 1, SPACES, by=OWNER, now=NOW)
    lines = await mappings.map_to_builder(KEY, 1, SPACES, by=OWNER, now=NOW)
    assert all(line.endswith("already published") for line in lines), lines
    assert len(await _mappings()) == 2


async def test_someone_without_a_grant_changes_nothing(published_metric):
    with pytest.raises(NotAPublisher):
        await mappings.map_to_builder(KEY, 1, SPACES, by=STRANGER, now=NOW)
    assert await _mappings() == []


async def test_a_draft_definition_is_not_mapped(published_metric):
    await dictionary.create_draft(replace(METRIC, name="Fill rate 425b"),
                                  by=OWNER, now=NOW)
    with pytest.raises(DictionaryError, match="draft"):
        await mappings.map_to_builder(KEY, 2, SPACES, by=OWNER, now=NOW)
    assert await _mappings() == []


async def test_an_approved_next_version_is_staged_beside_the_served_one(published_metric):
    """Mapping v2 while v1 is served stages v2's mapping and keeps v1's, so publishing v2 later
    has no gap in coverage (docs/business-dictionary.md)."""
    await mappings.map_to_builder(KEY, 1, SPACES[:1], by=OWNER, now=NOW)
    await dictionary.create_draft(replace(METRIC, name="Fill rate 425b"),
                                  by=OWNER, now=NOW)
    await dictionary.approve(KEY, 2, by=OWNER, now=NOW)
    await mappings.map_to_builder(KEY, 2, SPACES[:1], by=OWNER, now=NOW)
    rows = await _mappings()
    assert sorted((r.metric_version, r.status) for r in rows) == [(1, "published"),
                                                                  (2, "published")]


async def test_a_mapping_left_as_a_draft_is_finished_not_duplicated(published_metric):
    """A run cut short after its draft (the server stopped) is finished by the next run."""
    source = await mappings.builder_source(KEY, 1, by=OWNER, now=NOW)
    await mappings.create_draft(mappings.MappingDraft(metric_key=KEY, source_key=source,
                                                      customer_code="dict425a", precedence=1),
                                by=OWNER, now=NOW, metric_version=1)
    await mappings.map_to_builder(KEY, 1, ["dict425a"], by=OWNER, now=NOW)
    async with async_session() as db:
        count = await db.scalar(select(func.count()).select_from(DictionaryMapping).where(
            DictionaryMapping.customer_code == "dict425a"))
    assert count == 1
    [row] = await _mappings()
    assert row.status == "published"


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
