"""Review of Gate 2 step M: entities and typed relationships in the business dictionary.

An entity is a thing the business talks about (a site, a pick line, an item, a route, a
handheld). A typed relationship says how a metric or an entity relates to another: fill rate
counts pick lines and is measured per site; a pick line belongs to an item. Only a Data Publisher
records them; a relationship's kinds must fit its type, and both ends must exist (plan C10).
"""

from datetime import datetime, timezone

import pytest
from sqlalchemy import delete

from app.config.database import async_session
from app.persistence.models.business_dictionary import (
    DictionaryEntity,
    DictionaryMetric,
    DictionaryRelationship,
    DictionaryRoleGrant,
    DictionaryTerm,
)
from app.services.business_dictionary import entities
from app.services.business_dictionary import metrics as dictionary
from app.services.business_dictionary.metrics import DictionaryError, MetricDraft, NotAPublisher

OWNER, NOBODY = "owner-ent", "nobody-ent"
NOW = datetime(2026, 12, 22, 18, 0, tzinfo=timezone.utc)
KEY = "fill_rate_ent"


async def _wipe():
    async with async_session() as db:
        await db.execute(delete(DictionaryRelationship).where(
            DictionaryRelationship.created_by == OWNER))
        await db.execute(delete(DictionaryEntity).where(DictionaryEntity.created_by == OWNER))
        await db.execute(delete(DictionaryTerm).where(DictionaryTerm.metric_key == KEY))
        await db.execute(delete(DictionaryMetric).where(DictionaryMetric.metric_key == KEY))
        await db.execute(delete(DictionaryRoleGrant).where(DictionaryRoleGrant.principal == OWNER))
        await db.commit()


@pytest.fixture
async def publisher():
    await _wipe()
    await dictionary.grant_publisher(OWNER, scope="*", granted_by="server operator", now=NOW)
    await dictionary.create_draft(MetricDraft(
        key=KEY, name="Fill rate ent", counts="units picked of expected", grain="pick line",
        window="event time", missing_data="left out", unit="share", builder="fill_rate.2",
        output="fill_rate", aliases=()), by=OWNER, now=NOW)
    await dictionary.approve(KEY, 1, by=OWNER, now=NOW)
    await dictionary.publish(KEY, 1, by=OWNER, now=NOW)
    yield
    await _wipe()


async def test_entities_and_typed_relationships_are_recorded_and_read(publisher):
    await entities.add_entity("pick_line_ent", kind="pick_line", name="Pick line ent",
                              aliases=("order line ent",), by=OWNER, now=NOW)
    await entities.add_entity("site_ent", kind="site", name="Site ent", by=OWNER, now=NOW)
    await entities.relate("metric", KEY, "counts", "entity", "pick_line_ent", by=OWNER, now=NOW)
    await entities.relate("metric", KEY, "measured_per", "entity", "site_ent", by=OWNER, now=NOW)
    related = await entities.relations_of("metric", KEY)
    assert sorted((r.relation, r.object_key) for r in related) == [
        ("counts", "pick_line_ent"), ("measured_per", "site_ent")]


async def test_only_a_data_publisher_records_entities(publisher):
    with pytest.raises(NotAPublisher):
        await entities.add_entity("x_ent", kind="site", name="X", by=NOBODY, now=NOW)


async def test_a_relationship_must_fit_its_type_and_both_ends_must_exist(publisher):
    await entities.add_entity("item_ent", kind="item", name="Item ent", by=OWNER, now=NOW)
    with pytest.raises(DictionaryError, match="relation"):
        await entities.relate("metric", KEY, "loves", "entity", "item_ent", by=OWNER, now=NOW)
    with pytest.raises(DictionaryError, match="belongs_to"):
        await entities.relate("metric", KEY, "belongs_to", "entity", "item_ent", by=OWNER, now=NOW)
    with pytest.raises(DictionaryError, match="no entity"):
        await entities.relate("metric", KEY, "counts", "entity", "ghost_ent", by=OWNER, now=NOW)
    with pytest.raises(DictionaryError, match="published metric"):
        await entities.relate("metric", "ghost_metric", "counts", "entity", "item_ent",
                              by=OWNER, now=NOW)


def test_the_short_figures_are_outputs_of_the_fill_rate_builder():
    from app.services.business_dictionary.seed import SEED
    from app.services.report_builders import BUILDERS

    assert {"units_short", "short_lines"} <= set(BUILDERS["fill_rate.2"])
    assert {d.key for d in SEED} >= {"fill_rate", "lines_in_full", "short_lines", "units_short"}


def test_only_metric_words_skip_the_cannot_yet_reply_not_entity_words():
    from app.agent.gateway import routing

    assert 'request.glossary.get("metrics"' in open(routing.__file__).read()


# ---- Codex's second review of step M ----

async def test_review2_a_metric_relationship_is_served_only_while_its_version_is_published(
        publisher):
    await entities.add_entity("pick_line_ent2", kind="pick_line", name="Pick line ent2",
                              by=OWNER, now=NOW)
    await entities.relate("metric", KEY, "counts", "entity", "pick_line_ent2", by=OWNER, now=NOW)
    assert [r.object_key for r in await entities.relations_of("metric", KEY)] == ["pick_line_ent2"]
    await dictionary.block(KEY, 1, reason="rules changed", by=OWNER, now=NOW)
    assert await entities.relations_of("metric", KEY) == []



async def test_review3_a_metric_blocked_while_relating_is_refused(publisher, monkeypatch):
    await entities.add_entity("pick_line_ent3", kind="pick_line", name="Pick line ent3",
                              by=OWNER, now=NOW)
    real = entities._require_publisher

    async def block_first(db, by):
        await dictionary.block(KEY, 1, reason="changed meanwhile", by=OWNER, now=NOW)
        await real(db, by)

    monkeypatch.setattr(entities, "_require_publisher", block_first)
    with pytest.raises(DictionaryError, match="published"):
        await entities.relate("metric", KEY, "counts", "entity", "pick_line_ent3", by=OWNER,
                              now=NOW)
    monkeypatch.setattr(entities, "_require_publisher", real)
    async with async_session() as db:
        from sqlalchemy import select

        edges = (await db.execute(select(DictionaryRelationship).where(
            DictionaryRelationship.object_key == "pick_line_ent3"))).all()
    assert edges == []
