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
from app.persistence.models.business_dictionary import (
    DictionaryMapping,
    DictionaryMetric,
    DictionarySource,
)
from app.services import source_adapters
from app.services.business_dictionary.metrics import (
    APPROVED,
    BLOCKED,
    DRAFT,
    PUBLISHED,
    RETIRED,
    SHARED,
    DictionaryError,
    Metric,
    NotAPublisher,
    has_grant,
    published,
    version,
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
    if kind not in source_adapters.ADAPTER_KINDS.get(adapter, ()):
        raise DictionaryError(f"adapter {adapter!r} cannot back a source of kind {kind!r}")
    async with session_factory() as db:
        # one source per adapter, so the source a mapping names is the read that runs, never a
        # second label on the same read (third review of step M)
        owner = await db.scalar(select(DictionarySource.source_key).where(
            DictionarySource.adapter == adapter, DictionarySource.source_key != source_key))
        if owner is not None:
            raise DictionaryError(f"adapter {adapter!r} already backs source {owner!r}")
        if await db.get(DictionarySource, source_key) is None:
            db.add(DictionarySource(source_key=source_key, kind=kind, adapter=adapter,
                                    description=description, created_by=by, created_at=now))
            await db.commit()


async def create_draft(draft: MappingDraft, *, by: str, now: datetime,
                       metric_version: int | None = None,
                       session_factory: Callable = async_session) -> int:
    """Store a new draft version of the mapping and return its version number.

    (tmp-live, fill_rate, wms) -> 1, bound to the published fill_rate version ;
    (metric_version=2, approved but not yet published) -> staged for v2's cutover ;
    (an unknown source or a metric version that is neither approved nor published) -> error
    """
    # Step 1: Bind to an approved or published metric version and a known source whose adapter
    # supplies its figure, otherwise the mapping would point at a meaning nobody approved or at
    # code that cannot answer; the mapping records the version it was checked against.
    metric = await _bindable(draft.metric_key, metric_version, session_factory)
    if draft.covers_from and draft.covers_to and draft.covers_from > draft.covers_to:
        raise DictionaryError("a mapping's covered period ends before it starts")
    async with session_factory() as db:
        source = await db.get(DictionarySource, draft.source_key)
        if source is None:
            raise DictionaryError(f"source {draft.source_key!r} is not recorded")
        _require_supplies(source.adapter, metric.output, metric.builder)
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
        # Step 1: Lock the metric version the mapping was checked against and recheck it in this
        # transaction: it must still be approved (staged) or published, otherwise a publish that
        # paused while the metric moved on would serve under an old review (second review of
        # step M). The lock queues this publish behind a metric publication of that version.
        bound = await db.scalar(select(DictionaryMetric).where(
            DictionaryMetric.metric_key == metric_key,
            DictionaryMetric.version == row.metric_version).with_for_update())
        if bound is None or bound.status not in (APPROVED, PUBLISHED):
            state = bound.status if bound is not None else "missing"
            raise DictionaryError(f"mapping v{version} was checked against {metric_key} "
                                  f"v{row.metric_version}, which is {state}")
        source = await db.get(DictionarySource, source_key)
        _require_supplies(source.adapter, bound.output, bound.builder)
        # Step 2: Retire only the mapping served for the same metric version, so staging a
        # mapping for the next version never takes coverage from the current one.
        await db.execute(update(DictionaryMapping)
                         .where(*_identity(customer_code, metric_key, source_key),
                                DictionaryMapping.metric_version == row.metric_version,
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


async def builder_source(metric_key: str, metric_version: int, *, by: str, now: datetime,
                         session_factory: Callable = async_session) -> str:
    """The source of the one builder in this build that computes the definition, recorded once.

    (fill_rate v2, builder fill_rate.2) -> the fill-rate builder's source, "report_builder_fill_rate"
    when none is recorded yet ; (no builder, or two, compute it) -> DictionaryError
    """
    # Step 1: The definition names its formula, so exactly one builder may compute it; otherwise
    # the mapping would pick a reading nobody chose
    metric = await _bindable(metric_key, metric_version, session_factory)
    adapters = [name for name in source_adapters.ADAPTERS
                if "builder" in source_adapters.ADAPTER_KINDS.get(name, ())
                and source_adapters.supplies(name, metric.output, metric.builder)]
    if len(adapters) != 1:
        raise DictionaryError(f"{len(adapters)} builders compute {metric_key} v{metric_version} "
                              f"({metric.builder}); a mapping needs exactly one")
    adapter = adapters[0]
    # Step 2: Reuse the source that already backs the builder, because one adapter has one source
    async with session_factory() as db:
        recorded = await db.scalar(select(DictionarySource.source_key).where(
            DictionarySource.adapter == adapter))
    if recorded is not None:
        return recorded
    source_key = adapter.replace(":", "_")
    await add_source(source_key, kind="builder", adapter=adapter,
                     description=f"the {metric.builder} builder", by=by, now=now,
                     session_factory=session_factory)
    return source_key


async def map_to_builder(metric_key: str, metric_version: int, customer_codes: list[str], *,
                         by: str, now: datetime,
                         session_factory: Callable = async_session) -> list[str]:
    """Serve a definition from its builder in each data space, for every site, precedence 1;
    one line per space. The server command `business_dictionary.py map` (chunk 425).

    (fill_rate v2, [acme, acme-test]) -> ["fill_rate v2 in acme: published from ...", ...] ;
    (run again) -> "... already published" ; (no grant for a space) -> NotAPublisher, nothing kept
    """
    # Step 1: Refuse a person without a grant for every space before anything is written,
    # otherwise a refused run would leave a source or drafts behind
    async with session_factory() as db:
        for customer_code in customer_codes:
            await _require_publisher(db, by, customer_code)
    # Step 2: The builder's source, then each space's mapping through the usual lifecycle
    source_key = await builder_source(metric_key, metric_version, by=by, now=now,
                                      session_factory=session_factory)
    return [await _map_one(customer_code, metric_key, metric_version, source_key, by=by, now=now,
                           session_factory=session_factory)
            for customer_code in customer_codes]


async def _map_one(customer_code: str, metric_key: str, metric_version: int, source_key: str, *,
                   by: str, now: datetime, session_factory: Callable) -> str:
    """One space's mapping drafted, approved and published, finishing one a cut-short run left.

    (none yet) -> "... published from <source>" ; (published already) -> "... already published"
    """
    label = f"{metric_key} v{metric_version} in {customer_code}"
    # Step 1: A published mapping of this version stays as it is; a draft or approved one left by
    # a run that stopped is finished, so a second run never makes a second mapping
    async with session_factory() as db:
        rows = list((await db.execute(select(DictionaryMapping).where(
            *_identity(customer_code, metric_key, source_key),
            DictionaryMapping.metric_version == metric_version)
            .order_by(DictionaryMapping.version.desc()))).scalars())
    if any(row.status == PUBLISHED for row in rows):
        return f"{label}: already published"
    left = next((row for row in rows if row.status in (DRAFT, APPROVED)), None)
    # Step 2: Draft, approve and publish, each with its own checks and locks
    if left is None:
        version = await create_draft(
            MappingDraft(metric_key=metric_key, source_key=source_key,
                         customer_code=customer_code, precedence=1),
            by=by, now=now, metric_version=metric_version, session_factory=session_factory)
        status = DRAFT
    else:
        version, status = left.version, left.status
    if status == DRAFT:
        await approve(customer_code, metric_key, source_key, version, by=by, now=now,
                      session_factory=session_factory)
    await publish(customer_code, metric_key, source_key, version, by=by, now=now,
                  session_factory=session_factory)
    return f"{label}: published from {source_key}"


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


async def _bindable(metric_key: str, metric_version: int | None,
                    session_factory: Callable) -> Metric:
    """The metric version a mapping may be bound to: the published one by default, or a named
    version that is approved or published."""
    if metric_version is None:
        metric = await published(metric_key, session_factory=session_factory)
        if metric is None:
            raise DictionaryError(f"metric {metric_key!r} is not published")
        return metric
    try:
        metric = await version(metric_key, metric_version, session_factory=session_factory)
    except DictionaryError:
        raise DictionaryError(f"metric {metric_key!r} has no version {metric_version}") from None
    if metric.status not in (APPROVED, PUBLISHED):
        raise DictionaryError(f"metric {metric_key} v{metric_version} is {metric.status}")
    return metric


def _require_supplies(adapter: str, output: str, builder: str) -> None:
    """Refuse an adapter this build lacks, or that does not supply the metric's figure by the
    formula the metric names."""
    if not source_adapters.supplies(adapter, output, builder):
        raise DictionaryError(f"adapter {adapter!r} does not supply {output!r} by {builder!r} "
                              "in this build")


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
