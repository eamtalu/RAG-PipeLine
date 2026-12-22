"""Sources and mappings: where a customer's facts for a metric come from (plan C10).

A mapping binds a published metric to a source for one customer, for some or all of its sites,
over a covered period, with an explicit precedence. It follows the same lifecycle as a metric
definition (draft, approved, published, retired, blocked), with the same row locks. Approving,
publishing and blocking a mapping need a Data Publisher grant for "*" or for that very customer:
a customer's data owner can map their own sources but never another customer's, and never change
a shared metric definition (owner, 22 Dec 2026, Q2 a).

Example: tmp-live maps fill rate to the WMS builder for every site, precedence 1; a vendor API
for Brighton only, precedence 2. The resolver then picks the WMS for Brighton, and the vendor only
if the WMS mapping is blocked.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from typing import Callable

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.config.database import async_session
from app.persistence.models.business_dictionary import DictionaryMapping, DictionarySource
from app.services import source_adapters
from app.services.business_dictionary.metrics import (
    APPROVED,
    BLOCKED,
    DRAFT,
    PUBLISHED,
    RETIRED,
    SHARED,
    DictionaryError,
    NotAPublisher,
    has_grant,
    published,
)

SOURCE_KINDS = ("builder", "database", "api")


@dataclass(frozen=True)
class MappingDraft:
    """What a data owner proposes: this metric, for this customer, from this source."""

    metric_key: str
    source_key: str
    customer_code: str
    precedence: int
    sites: tuple[str, ...] | None = None
    covers_from: date | None = None
    covers_to: date | None = None
    identity_rule: str | None = None


@dataclass(frozen=True)
class MappingView:
    """A published mapping as the resolver reads it."""

    metric_key: str
    source_key: str
    customer_code: str
    sites: tuple[str, ...] | None
    covers_from: date | None
    covers_to: date | None
    precedence: int
    version: int
    adapter: str
    metric_version: int = 1


async def add_source(source_key: str, *, kind: str, adapter: str, description: str, by: str,
                     now: datetime, session_factory: Callable = async_session) -> None:
    """Record a source; its adapter is code, so a source is added with the code that reaches it."""
    if kind not in SOURCE_KINDS:
        raise DictionaryError(f"a source is one of {SOURCE_KINDS}, not {kind!r}")
    if adapter not in source_adapters.ADAPTERS:
        raise DictionaryError(f"adapter {adapter!r} is not in this build, so the source could "
                              f"never answer")
    async with session_factory() as db:
        if await db.get(DictionarySource, source_key) is None:
            db.add(DictionarySource(source_key=source_key, kind=kind, adapter=adapter,
                                    description=description, created_by=by, created_at=now))
            await db.commit()


async def create_draft(draft: MappingDraft, *, by: str, now: datetime,
                       session_factory: Callable = async_session) -> int:
    """Store a new draft version of the mapping and return its version number.

    (tmp-live, fill_rate, wms) -> 1 ; (an unknown source or unpublished metric) -> DictionaryError
    """
    # Step 1: Bind only a published metric to a known source whose adapter supplies its figure,
    # otherwise the mapping would point at a meaning nobody approved or at code that cannot
    # answer; the mapping records the metric version it was checked against.
    metric = await published(draft.metric_key, session_factory=session_factory)
    if metric is None:
        raise DictionaryError(f"metric {draft.metric_key!r} is not published")
    if draft.covers_from and draft.covers_to and draft.covers_from > draft.covers_to:
        raise DictionaryError("a mapping's covered period ends before it starts")
    async with session_factory() as db:
        source = await db.get(DictionarySource, draft.source_key)
        if source is None:
            raise DictionaryError(f"source {draft.source_key!r} is not recorded")
        _require_supplies(source.adapter, metric.output)
        # Step 2: Number the version after the last one of this customer, metric and source.
        last = await db.scalar(select(func.max(DictionaryMapping.version)).where(
            *_identity(draft.customer_code, draft.metric_key, draft.source_key)))
        version = (last or 0) + 1
        db.add(DictionaryMapping(
            customer_code=draft.customer_code, metric_key=draft.metric_key,
            metric_version=metric.version, source_key=draft.source_key, version=version,
            status=DRAFT,
            sites=list(draft.sites) if draft.sites is not None else None,
            covers_from=draft.covers_from, covers_to=draft.covers_to,
            precedence=draft.precedence, identity_rule=draft.identity_rule,
            created_by=by, created_at=now))
        await db.commit()
    return version


async def approve(customer_code: str, metric_key: str, source_key: str, version: int, *, by: str,
                  now: datetime, session_factory: Callable = async_session) -> None:
    """Record that a Data Publisher for this customer checked the draft. (draft) -> approved"""
    async with session_factory() as db:
        await _require_publisher(db, by, customer_code)
        row = await _row(db, customer_code, metric_key, source_key, version)
        if row.status != DRAFT:
            raise DictionaryError(f"mapping v{version} is {row.status}; only a draft is approved")
        row.status, row.approved_by, row.approved_at = APPROVED, by, now
        await db.commit()


async def publish(customer_code: str, metric_key: str, source_key: str, version: int, *, by: str,
                  now: datetime, session_factory: Callable = async_session) -> None:
    """Serve an approved version, retiring the version of the same binding served before it."""
    async with session_factory() as db:
        await _require_publisher(db, by, customer_code)
        row = await _row(db, customer_code, metric_key, source_key, version)
        if row.status != APPROVED:
            raise DictionaryError(f"mapping v{version} is {row.status}; only an approved version "
                                  f"is published")
        # Step 1: Publish only against the metric version it was checked for, and only to an
        # adapter that still supplies the figure, otherwise a changed meaning or a removed
        # adapter would serve under an old review.
        served = await published(metric_key, session_factory=session_factory)
        if served is None or served.version != row.metric_version:
            raise DictionaryError(f"mapping v{version} was checked against {metric_key} "
                                  f"v{row.metric_version}, which is not the published version")
        source = await db.get(DictionarySource, source_key)
        _require_supplies(source.adapter, served.output)
        await db.execute(update(DictionaryMapping)
                         .where(*_identity(customer_code, metric_key, source_key),
                                DictionaryMapping.status == PUBLISHED)
                         .values(status=RETIRED, retired_at=now))
        row.status, row.published_by, row.published_at = PUBLISHED, by, now
        await db.commit()


async def block(customer_code: str, metric_key: str, source_key: str, version: int, *,
                reason: str, by: str, now: datetime,
                session_factory: Callable = async_session) -> None:
    """Stop a mapping version from being served, with the reason; the next precedence takes over.

    (WMS mapping blocked: "contract check failed") -> the vendor mapping serves, or nothing does
    """
    async with session_factory() as db:
        await _require_publisher(db, by, customer_code)
        row = await _row(db, customer_code, metric_key, source_key, version)
        row.status, row.blocked_by, row.blocked_at, row.blocked_reason = BLOCKED, by, now, reason
        await db.commit()


async def published_views(customer_code: str, metric_key: str, *,
                          session_factory: Callable = async_session) -> list[MappingView]:
    """The customer's published mappings of a metric, with each source's adapter."""
    async with session_factory() as db:
        rows = (await db.execute(
            select(DictionaryMapping, DictionarySource.adapter)
            .join(DictionarySource, DictionarySource.source_key == DictionaryMapping.source_key)
            .where(DictionaryMapping.customer_code == customer_code,
                   DictionaryMapping.metric_key == metric_key,
                   DictionaryMapping.status == PUBLISHED)
            .limit(100))).all()
    return [MappingView(metric_key=m.metric_key, source_key=m.source_key,
                        customer_code=m.customer_code,
                        sites=tuple(m.sites) if m.sites is not None else None,
                        covers_from=m.covers_from, covers_to=m.covers_to,
                        precedence=m.precedence, version=m.version, adapter=adapter)
            for m, adapter in rows]


def _require_supplies(adapter: str, output: str) -> None:
    """Refuse an adapter this build lacks or that does not supply the metric's figure."""
    if not source_adapters.supplies(adapter, output):
        raise DictionaryError(f"adapter {adapter!r} does not supply {output!r} in this build")


async def _require_publisher(db: AsyncSession, principal: str, customer_code: str) -> None:
    """Refuse anyone without a grant for "*" or for this customer."""
    is_shared = await has_grant(db, principal, SHARED)
    if not (is_shared or await has_grant(db, principal, customer_code)):
        raise NotAPublisher(f"{principal} holds no Data Publisher grant for {customer_code}")


async def _row(db: AsyncSession, customer_code: str, metric_key: str, source_key: str,
               version: int) -> DictionaryMapping:
    """The stored version, locked until the transaction ends so changes queue."""
    row = await db.scalar(select(DictionaryMapping).where(
        *_identity(customer_code, metric_key, source_key), DictionaryMapping.version == version)
        .with_for_update())
    if row is None:
        raise DictionaryError(f"no mapping {customer_code}/{metric_key}/{source_key} v{version}")
    return row


def _identity(customer_code: str, metric_key: str, source_key: str) -> tuple:
    return (DictionaryMapping.customer_code == customer_code,
            DictionaryMapping.metric_key == metric_key,
            DictionaryMapping.source_key == source_key)


__all__ = ["BLOCKED", "MappingDraft", "MappingView", "add_source", "approve", "block",
           "create_draft", "publish", "published_views"]
