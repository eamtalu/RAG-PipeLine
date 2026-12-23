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

from dataclasses import dataclass, replace
from datetime import date, datetime
from typing import Awaitable, Callable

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
                  now: datetime, session_factory: Callable = async_session,
                  recheck: Callable[[AsyncSession], Awaitable[None]] | None = None) -> None:
    """Serve an approved version, retiring the version of the same binding served before it.
    `recheck` runs under the metric version's lock, which every publish of that version takes,
    so what it reads cannot change before this publish commits (chunk 425, Codex P15)."""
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
        # Step 2: Never serve two mappings of this version that cover one site and day at one
        # precedence: the resolver would refuse every such request (Codex P16); and run the
        # caller's own recheck, both under the lock every change of this version takes first
        # (`_row`), so a block or a publish cannot land between these checks and the commit
        await _refuse_equal_precedence(db, row)
        if recheck is not None:
            await recheck(db)
        # Step 3: Retire only the mapping served for the same metric version, so staging a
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
    adapter = await _builder_of(metric_key, metric_version, session_factory)
    return await _record_source(adapter, metric_key, metric_version, by=by, now=now,
                                session_factory=session_factory)


async def map_to_builder(metric_key: str, metric_version: int, customer_codes: list[str], *,
                         by: str, now: datetime,
                         session_factory: Callable = async_session) -> list[str]:
    """Serve a definition from its builder in each data space, for every site, precedence 1;
    one line per space. The server command `business_dictionary.py map` (chunk 425).

    (fill_rate v2, [acme, acme-test]) -> ["fill_rate v2 in acme: published from ...", ...] ;
    (run again) -> "... already published" ; (no grant, a blocked mapping, another source or a
    scoped mapping in any space) -> refused, nothing written in any space
    """
    # Step 1: Refuse a space named twice and a person without a grant for every space before
    # anything is written, otherwise a refused run would leave a source or drafts behind, and
    # two plans for one space would publish twice (Codex P15)
    repeated = sorted({code for code in customer_codes if customer_codes.count(code) > 1})
    if repeated:
        raise DictionaryError(f"{', '.join(repeated)} named twice; name each space once")
    async with session_factory() as db:
        for customer_code in customer_codes:
            await _require_publisher(db, by, customer_code)
    # Step 2: Choose the builder and plan every space read-only, so one space that must be
    # mapped by hand (Codex P14) stops the whole run before any space is changed
    adapter = await _builder_of(metric_key, metric_version, session_factory)
    async with session_factory() as db:
        recorded = await db.scalar(select(DictionarySource.source_key).where(
            DictionarySource.adapter == adapter))
        plans = [await _plan(db, customer_code, metric_key, metric_version, recorded)
                 for customer_code in customer_codes]
    # Step 3: Record the source, then each space's mapping through the usual lifecycle
    source_key = await _record_source(adapter, metric_key, metric_version, by=by, now=now,
                                      session_factory=session_factory)
    return [await _carry_out(plan, source_key, by=by, now=now, session_factory=session_factory)
            for plan in plans]


@dataclass(frozen=True)
class _Plan:
    """What `map` will do in one space: nothing, finish a left mapping, or start one."""

    customer_code: str
    metric_key: str
    metric_version: int
    is_published: bool = False
    left_version: int | None = None
    left_status: str | None = None


async def _builder_of(metric_key: str, metric_version: int, session_factory: Callable) -> str:
    """The one builder adapter in this build that computes the definition's formula.

    (fill_rate v2, builder fill_rate.2) -> "report_builder:fill_rate" ; (none or two) -> error
    """
    metric = await _bindable(metric_key, metric_version, session_factory)
    adapters = [name for name in source_adapters.ADAPTERS
                if "builder" in source_adapters.ADAPTER_KINDS.get(name, ())
                and source_adapters.supplies(name, metric.output, metric.builder)]
    if len(adapters) != 1:
        raise DictionaryError(f"{len(adapters)} builders compute {metric_key} v{metric_version} "
                              f"({metric.builder}); a mapping needs exactly one")
    return adapters[0]


async def _record_source(adapter: str, metric_key: str, metric_version: int, *, by: str,
                         now: datetime, session_factory: Callable) -> str:
    """The source backing the adapter, recorded under the adapter's own name when there is none.

    ("report_builder:fill_rate", none recorded) -> "report_builder_fill_rate" ; (that key already
    names another adapter) -> DictionaryError, never a mapping to the wrong read
    """
    async with session_factory() as db:
        recorded = await db.scalar(select(DictionarySource.source_key).where(
            DictionarySource.adapter == adapter))
        source_key = recorded or adapter.replace(":", "_")
        taken = await db.get(DictionarySource, source_key)
    if taken is not None and taken.adapter != adapter:
        raise DictionaryError(f"source {source_key!r} already names adapter {taken.adapter!r}, "
                              f"not {adapter!r}; record the builder's source by hand")
    if taken is None:
        await add_source(source_key, kind="builder", adapter=adapter,
                         description=f"the builder of {metric_key} v{metric_version}", by=by,
                         now=now, session_factory=session_factory)
        # another person may have recorded the key meanwhile, so read back what it names
        async with session_factory() as db:
            taken = await db.get(DictionarySource, source_key)
        if taken is None or taken.adapter != adapter:
            named = taken.adapter if taken is not None else "nothing"
            raise DictionaryError(f"source {source_key!r} names adapter {named!r}, not "
                                  f"{adapter!r}; record the builder's source by hand")
    return source_key


async def _plan(db: AsyncSession, customer_code: str, metric_key: str, metric_version: int,
                source_key: str | None) -> _Plan:
    """What `map` may do in one space, read-only; DictionaryError where a person must decide.

    (no mapping) -> start ; (the builder's all-sites mapping published) -> nothing ; (blocked, or
    another source, or a scoped mapping of the builder) -> DictionaryError with the reason
    """
    plan = _Plan(customer_code, metric_key, metric_version)
    rows = await _live_rows(db, customer_code, metric_key, metric_version)
    # Steps 1 and 2: Leave a person's choices alone (see `_refuse_choices`)
    _refuse_choices(rows, f"{metric_key} v{metric_version} in {customer_code}", source_key)
    # Step 3: The builder's all-sites mapping: published, or left half-way by a stopped run
    if any(row.status == PUBLISHED for row in rows):
        return replace(plan, is_published=True)
    left = next((row for row in rows if row.status in (DRAFT, APPROVED)), None)
    if left is not None:
        return replace(plan, left_version=left.version, left_status=left.status)
    return plan


async def _live_rows(db: AsyncSession, customer_code: str, metric_key: str,
                     metric_version: int) -> list[DictionaryMapping]:
    """The space's mappings of a definition version that are not retired, newest first."""
    return list((await db.execute(select(DictionaryMapping).where(
        DictionaryMapping.customer_code == customer_code,
        DictionaryMapping.metric_key == metric_key,
        DictionaryMapping.metric_version == metric_version,
        DictionaryMapping.status != RETIRED)
        .order_by(DictionaryMapping.version.desc()))).scalars())


def _refuse_choices(rows: list[DictionaryMapping], label: str, source_key: str | None) -> None:
    """Refuse where a person decided otherwise: a blocked builder mapping, another live source,
    or the builder on its own terms. (only the builder's all-sites mappings) -> None"""
    for row in rows:
        # Step 1: A blocked mapping of the builder stays blocked: a rerun must never undo a block
        if row.source_key == source_key and row.status == BLOCKED:
            raise DictionaryError(f"{label}: the mapping from {source_key} v{row.version} is "
                                  f"blocked ({row.blocked_reason}); unblock it deliberately")
        # Step 2: Another live source, or the builder on its own terms, is a choice a person made;
        # an all-sites precedence 1 mapping beside it would clash or widen it
        if row.status == BLOCKED:
            continue
        if row.source_key != source_key:
            raise DictionaryError(f"{label} is mapped from {row.source_key}; map it by hand")
        if (row.sites is not None or row.covers_from is not None or row.covers_to is not None
                or row.precedence != 1 or row.identity_rule is not None):
            raise DictionaryError(f"{label} has a mapping from {source_key} with its own sites, "
                                  f"period or precedence; map it by hand")


async def _carry_out(plan: _Plan, source_key: str, *, by: str, now: datetime,
                     session_factory: Callable) -> str:
    """One space's plan: draft, approve and publish, each with its own checks and locks.

    (start) -> "... published from <source>" ; (published already) -> "... already published"
    """
    label = f"{plan.metric_key} v{plan.metric_version} in {plan.customer_code}"
    if plan.is_published:
        return f"{label}: already published"
    # Step 1: Start a draft, or carry on with the one a stopped run left, through approval
    version, status = plan.left_version, plan.left_status
    if version is None:
        version = await create_draft(
            MappingDraft(metric_key=plan.metric_key, source_key=source_key,
                         customer_code=plan.customer_code, precedence=1),
            by=by, now=now, metric_version=plan.metric_version, session_factory=session_factory)
        status = DRAFT
    if status == DRAFT:
        await approve(plan.customer_code, plan.metric_key, source_key, version, by=by, now=now,
                      session_factory=session_factory)
    # Step 2: Check the person's choices again under the publish lock, because another publisher
    # may have mapped the space since the plan was made (Codex P15)
    async def recheck(db: AsyncSession) -> None:
        rows = await _live_rows(db, plan.customer_code, plan.metric_key, plan.metric_version)
        _refuse_choices(rows, label, source_key)

    await publish(plan.customer_code, plan.metric_key, source_key, version, by=by, now=now,
                  session_factory=session_factory, recheck=recheck)
    return f"{label}: published from {source_key}"


async def _refuse_equal_precedence(db: AsyncSession, row: DictionaryMapping) -> None:
    """Refuse publishing a mapping beside a published one of another source, for the same
    version, at the same precedence, covering a common site and day.

    (builder all sites p1 published; vendor all sites p1) -> DictionaryError ; (vendor BRI only,
    builder LON only, both p1) -> None ; (vendor p2) -> None
    """
    others = (await db.execute(select(DictionaryMapping).where(
        DictionaryMapping.customer_code == row.customer_code,
        DictionaryMapping.metric_key == row.metric_key,
        DictionaryMapping.metric_version == row.metric_version,
        DictionaryMapping.source_key != row.source_key,
        DictionaryMapping.precedence == row.precedence,
        DictionaryMapping.status == PUBLISHED))).scalars()
    for other in others:
        shares_site = (row.sites is None or other.sites is None
                       or bool(set(row.sites) & set(other.sites)))
        shares_day = ((row.covers_to is None or other.covers_from is None
                       or other.covers_from <= row.covers_to)
                      and (other.covers_to is None or row.covers_from is None
                           or row.covers_from <= other.covers_to))
        if shares_site and shares_day:
            raise DictionaryError(
                f"{row.customer_code}/{row.metric_key} v{row.metric_version} is already served "
                f"from {other.source_key} at precedence {row.precedence} for the same sites and "
                f"days; choose another precedence or block that mapping first")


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
                        precedence=m.precedence, version=m.version, adapter=adapter,
                        metric_version=m.metric_version)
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
    """The stored version, locked until the transaction ends so changes queue.

    (dict/fill_rate/wms v2) -> the row, after its metric version's lock ; (none) -> DictionaryError
    """
    where = (*_identity(customer_code, metric_key, source_key), DictionaryMapping.version == version)
    # Step 1: Take the metric version's lock before any mapping row, in every change, so a
    # publish retiring a row and a block of that row queue in one order and never deadlock
    # (Codex P17); a mapping's metric version never changes, so reading it unlocked is safe
    bound = await db.scalar(select(DictionaryMapping.metric_version).where(*where))
    if bound is None:
        raise DictionaryError(f"no mapping {customer_code}/{metric_key}/{source_key} v{version}")
    await db.execute(select(DictionaryMetric.version).where(
        DictionaryMetric.metric_key == metric_key, DictionaryMetric.version == bound)
        .with_for_update())
    # Step 2: Then the row itself
    return await db.scalar(select(DictionaryMapping).where(*where).with_for_update())


def _identity(customer_code: str, metric_key: str, source_key: str) -> tuple:
    return (DictionaryMapping.customer_code == customer_code,
            DictionaryMapping.metric_key == metric_key,
            DictionaryMapping.source_key == source_key)


__all__ = ["BLOCKED", "MappingDraft", "MappingView", "add_source", "approve", "block",
           "create_draft", "publish", "published_views"]
