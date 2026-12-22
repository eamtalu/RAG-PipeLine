"""Entities and typed relationships: what the business talks about and how its words relate.

An entity is a thing the business names (a site, a pick line, an item, a route, a handheld). A
typed relationship says how a published metric or an entity relates to an entity:

| relation     | from   | to     | example                          |
|--------------|--------|--------|----------------------------------|
| counts       | metric | entity | fill rate counts pick lines      |
| measured_per | metric | entity | fill rate is measured per site   |
| belongs_to   | entity | entity | a pick line belongs to an item   |

Only a shared Data Publisher records them; both ends must exist (a metric end must be published),
so the graph never points at a meaning nobody approved (plan C10). Kept in PostgreSQL; a graph
database is not a Gate 2 dependency.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Callable

from sqlalchemy import select

from app.config.database import async_session
from app.persistence.models.business_dictionary import (
    DictionaryEntity,
    DictionaryMetric,
    DictionaryRelationship,
)
from app.services.business_dictionary.metrics import (
    PUBLISHED,
    DictionaryError,
    _require_publisher,
)

ENTITY_KINDS = ("site", "pick_line", "item", "route", "handheld", "delivery", "location")
#: each relation and the kinds of its two ends
RELATIONS = {"counts": ("metric", "entity"), "measured_per": ("metric", "entity"),
             "belongs_to": ("entity", "entity")}


@dataclass(frozen=True)
class Relationship:
    subject_kind: str
    subject_key: str
    relation: str
    object_kind: str
    object_key: str


async def add_entity(entity_key: str, *, kind: str, name: str, by: str, now: datetime,
                     aliases: tuple[str, ...] = (),
                     session_factory: Callable = async_session) -> None:
    """Record an entity, published at once by a Data Publisher; an existing key is left alone."""
    if kind not in ENTITY_KINDS:
        raise DictionaryError(f"an entity is one of {ENTITY_KINDS}, not {kind!r}")
    async with session_factory() as db:
        await _require_publisher(db, by)
        if await db.get(DictionaryEntity, entity_key) is None:
            db.add(DictionaryEntity(entity_key=entity_key, kind=kind, name=name,
                                    aliases=list(aliases), status=PUBLISHED, created_by=by,
                                    created_at=now))
            await db.commit()


async def relate(subject_kind: str, subject_key: str, relation: str, object_kind: str,
                 object_key: str, *, by: str, now: datetime,
                 session_factory: Callable = async_session) -> None:
    """Record a typed relationship between two existing ends.

    ("metric", "fill_rate", "counts", "entity", "pick_line") -> recorded ;
    ("metric", "fill_rate", "belongs_to", ...) -> DictionaryError (belongs_to joins entities)
    """
    # Step 1: The relation must exist and its ends must be of the kinds it joins, otherwise
    # "fill rate belongs to an item" could enter the graph.
    kinds = RELATIONS.get(relation)
    if kinds is None:
        raise DictionaryError(f"relation {relation!r} is not one of {sorted(RELATIONS)}")
    if (subject_kind, object_kind) != kinds:
        raise DictionaryError(f"{relation} joins a {kinds[0]} to a {kinds[1]}")
    async with session_factory() as db:
        await _require_publisher(db, by)
        # Step 2: Check both ends and bind the exact published version in this transaction,
        # locking the metric version row so it cannot be blocked or replaced meanwhile (third
        # review of step M).
        subject_version = await _locked_end(db, subject_kind, subject_key)
        await _locked_end(db, object_kind, object_key)
        exists = await db.scalar(select(DictionaryRelationship.id).where(
            DictionaryRelationship.subject_kind == subject_kind,
            DictionaryRelationship.subject_key == subject_key,
            DictionaryRelationship.subject_version.is_not_distinct_from(subject_version),
            DictionaryRelationship.relation == relation,
            DictionaryRelationship.object_kind == object_kind,
            DictionaryRelationship.object_key == object_key))
        if exists is None:
            db.add(DictionaryRelationship(
                subject_kind=subject_kind, subject_key=subject_key,
                subject_version=subject_version, relation=relation,
                object_kind=object_kind, object_key=object_key, status=PUBLISHED,
                created_by=by, created_at=now))
        await db.commit()


async def relations_of(subject_kind: str, subject_key: str, *,
                       session_factory: Callable = async_session) -> list[Relationship]:
    """The relationships starting at this metric or entity whose ends are published now: a metric
    relationship only for the version served now, never carried to a replacement or a block.

    (fill_rate v1 published) -> its v1 relationships ; (fill_rate blocked) -> []
    """
    rel = DictionaryRelationship
    query = (select(rel)
             .join(DictionaryEntity, DictionaryEntity.entity_key == rel.object_key)
             .where(rel.subject_kind == subject_kind, rel.subject_key == subject_key,
                    rel.status == PUBLISHED, DictionaryEntity.status == PUBLISHED))
    if subject_kind == "metric":
        # one query joins the exact published version, so a block or a replacement between two
        # reads can never serve another version's edges (third review of step M)
        query = query.join(DictionaryMetric, (DictionaryMetric.metric_key == rel.subject_key)
                           & (DictionaryMetric.version == rel.subject_version)
                           & (DictionaryMetric.status == PUBLISHED))
    async with session_factory() as db:
        rows = (await db.execute(query.limit(200))).scalars()
        return [Relationship(r.subject_kind, r.subject_key, r.relation, r.object_kind,
                             r.object_key) for r in rows]


async def _locked_end(db, kind: str, key: str) -> int | None:
    """Lock and check one end; a metric end returns its published version, an entity None."""
    if kind == "metric":
        row = await db.scalar(select(DictionaryMetric).where(
            DictionaryMetric.metric_key == key, DictionaryMetric.status == PUBLISHED)
            .with_for_update(read=True))
        if row is None:
            raise DictionaryError(f"{key!r} is not a published metric")
        return row.version
    entity = await db.scalar(select(DictionaryEntity).where(DictionaryEntity.entity_key == key)
                             .with_for_update(read=True))
    if entity is None or entity.status != PUBLISHED:
        raise DictionaryError(f"no entity {key!r}")
    return None
