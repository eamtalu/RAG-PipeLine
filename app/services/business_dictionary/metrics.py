"""Metric definitions: versioned, moved from draft to published by a Data Publisher, never edited
once published.

The lifecycle of one metric key (owner decisions, 22 Dec 2026):

- a draft can be edited; approving it records who checked the meaning;
- publishing an approved version makes it the one served, and retires the version served before;
- a published version never changes: a change is a new version;
- any version can be blocked with a reason, and a blocked version is never served;
- approving, publishing and blocking need the Data Publisher role as a grant with a scope. A
  shared definition needs a shared grant ("*"); a grant for one customer can never act on it;
- every change locks the version's row first, so an edit and an approval never interleave: an
  edit in progress makes the approval wait, and an edit after approval is refused;
- the words of published versions are rows keyed by the word (`dictionary_terms`), written in
  the publishing transaction, so two published metrics never answer to one word.

Example: the owner, holding a "*" grant, approves and publishes "fill_rate" version 1; a
Supervisor without a grant who tries to publish gets NotAPublisher; publishing version 2 later
retires version 1.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from datetime import datetime
from typing import Callable

from sqlalchemy import delete, func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config.database import async_session
from app.persistence.models.business_dictionary import (
    DictionaryMetric,
    DictionaryRoleGrant,
    DictionaryTerm,
)
from app.services.report_builders import BUILDERS

PUBLISHER = "data_publisher"
SHARED = "*"
DRAFT, APPROVED, PUBLISHED = "draft", "approved", "published"
RETIRED, BLOCKED = "retired", "blocked"


class DictionaryError(ValueError):
    """A dictionary change that breaks one of its rules."""


class NotAPublisher(DictionaryError):
    """The person holds no Data Publisher grant for this definition."""


@dataclass(frozen=True)
class MetricDraft:
    """What a person proposes a metric means."""

    key: str
    name: str
    counts: str
    grain: str
    window: str
    missing_data: str
    unit: str
    builder: str
    output: str
    aliases: tuple[str, ...] = ()


@dataclass(frozen=True)
class Metric:
    """One stored version of a metric definition."""

    key: str
    version: int
    status: str
    name: str
    counts: str
    grain: str
    window: str
    missing_data: str
    unit: str
    builder: str
    output: str
    aliases: tuple[str, ...]
    approved_by: str | None
    published_by: str | None
    blocked_reason: str | None


def normalise(words: str) -> str:
    """Words as the dictionary matches them, the same rule as the Ask routing's
    (`app/agent/intent/glossary._plain`, kept equal by a test): accents removed, case folded,
    every run of punctuation, hyphens and underscores one space (fifth and sixth reviews).

    >>> normalise("  Fill-Rate "), normalise("Taux de Conformité"), normalise("kpi_042")
    ('fill rate', 'taux de conformite', 'kpi 042')
    """
    without_accents = "".join(c for c in unicodedata.normalize("NFKD", words)
                              if not unicodedata.combining(c))
    return " ".join(re.sub(r"[\W_]+", " ", without_accents).split()).casefold()


async def create_draft(draft: MetricDraft, *, by: str, now: datetime,
                       session_factory: Callable = async_session) -> int:
    """Store a new draft version of the metric and return its version number.

    (fill_rate, first time) -> 1 ; (fill_rate again) -> 2 ; (an unknown builder) -> DictionaryError
    """
    _check_draft(draft)
    async with session_factory() as db:
        # Step 1: Refuse a word another published metric already answers to, otherwise one
        # question could resolve to two definitions.
        await _check_aliases_free(db, draft)
        # Step 2: Number the version after the last one of the key.
        last = await db.scalar(select(func.max(DictionaryMetric.version))
                               .where(DictionaryMetric.metric_key == draft.key))
        version = (last or 0) + 1
        db.add(DictionaryMetric(metric_key=draft.key, version=version, status=DRAFT,
                                created_by=by, created_at=now, **_columns(draft)))
        await db.commit()
    return version


async def update_draft(key: str, version: int, draft: MetricDraft, *, by: str,
                       session_factory: Callable = async_session) -> None:
    """Change a draft; anything past draft is refused, because it was checked as it stands."""
    _check_draft(draft)
    async with session_factory() as db:
        row = await _row(db, key, version, lock=True)
        if row.status != DRAFT:
            raise DictionaryError(f"{key} v{version} is {row.status}; only a draft can change")
        await _check_aliases_free(db, draft)
        for column, value in _columns(draft).items():
            setattr(row, column, value)
        await db.commit()


async def approve(key: str, version: int, *, by: str, now: datetime,
                  session_factory: Callable = async_session) -> None:
    """Record that a Data Publisher checked the draft's meaning. (draft, publisher) -> approved"""
    async with session_factory() as db:
        await _require_publisher(db, by)
        row = await _row(db, key, version, lock=True)
        if row.status != DRAFT:
            raise DictionaryError(f"{key} v{version} is {row.status}; only a draft is approved")
        row.status, row.approved_by, row.approved_at = APPROVED, by, now
        await db.commit()


async def publish(key: str, version: int, *, by: str, now: datetime,
                  session_factory: Callable = async_session) -> None:
    """Make an approved version the one served, retiring the version served before it.

    (approved v2, v1 published) -> v2 published, v1 retired ; (a draft) -> DictionaryError
    """
    async with session_factory() as db:
        await _require_publisher(db, by)
        row = await _row(db, key, version, lock=True)
        if row.status != APPROVED:
            raise DictionaryError(f"{key} v{version} is {row.status}; only an approved version "
                                  f"is published")
        # Step 1: Retire the version served now, in the same transaction, so there is never a
        # moment with two published versions or none.
        await db.execute(update(DictionaryMetric)
                         .where(DictionaryMetric.metric_key == key,
                                DictionaryMetric.status == PUBLISHED)
                         .values(status=RETIRED, retired_at=now))
        row.status, row.published_by, row.published_at = PUBLISHED, by, now
        # Step 2: Claim the version's words; a word another published metric holds fails the
        # whole publication, because the word is the key of dictionary_terms.
        words = sorted(_words_of(_metric(row)))
        await db.execute(delete(DictionaryTerm).where(DictionaryTerm.metric_key == key))
        db.add_all([DictionaryTerm(term=term, metric_key=key, version=version) for term in words])
        try:
            await db.flush()
        except IntegrityError:
            await db.rollback()
            raise DictionaryError(
                f"{key} v{version} was not published: {await _taken(key, words, session_factory)}"
            ) from None
        await db.commit()


async def block(key: str, version: int, *, reason: str, by: str, now: datetime,
                session_factory: Callable = async_session) -> None:
    """Stop a version from ever being served, with the reason. (published v1) -> blocked"""
    async with session_factory() as db:
        await _require_publisher(db, by)
        row = await _row(db, key, version, lock=True)
        if row.status == PUBLISHED:
            # a blocked version answers to no word any more
            await db.execute(delete(DictionaryTerm).where(DictionaryTerm.metric_key == key))
        row.status, row.blocked_by, row.blocked_at, row.blocked_reason = BLOCKED, by, now, reason
        await db.commit()


async def published(key: str, *, session_factory: Callable = async_session) -> Metric | None:
    """The version of the metric served now; None when none is published."""
    async with session_factory() as db:
        row = await db.scalar(select(DictionaryMetric).where(
            DictionaryMetric.metric_key == key, DictionaryMetric.status == PUBLISHED))
    return _metric(row) if row else None


async def version(key: str, number: int, *, session_factory: Callable = async_session) -> Metric:
    """One stored version, whatever its status; DictionaryError when there is none."""
    async with session_factory() as db:
        return _metric(await _row(db, key, number))


async def latest(key: str, *, session_factory: Callable = async_session) -> Metric | None:
    """The key's highest version in any state, or None for a key never written.

    (fill_rate with v1 published and v2 draft) -> v2 ; (unknown key) -> None
    """
    async with session_factory() as db:
        row = await db.scalar(select(DictionaryMetric).where(DictionaryMetric.metric_key == key)
                              .order_by(DictionaryMetric.version.desc()).limit(1))
    return None if row is None else _metric(row)


def matches(metric: Metric, draft: MetricDraft) -> bool:
    """Whether a stored version says exactly what the draft proposes.

    (v1 stored with builder "fill_rate", the draft names "fill_rate.2") -> False
    """
    stored = {"name": metric.name, "counts": metric.counts, "grain": metric.grain,
              "window_rule": metric.window, "missing_data": metric.missing_data,
              "unit": metric.unit, "builder": metric.builder, "output": metric.output,
              "aliases": list(metric.aliases)}
    return stored == _columns(draft)


async def find_by_term(words: str, *, session_factory: Callable = async_session) -> Metric | None:
    """The published metric these words name, by its key, name or an alias; None for no match.

    ("Fill-Rate") -> fill_rate ; ("weather") -> None ; (a word v2 dropped, while v2 is being
    published) -> v1 or None, never v2
    """
    # One query joins the word to the exact version that owns it and requires that version to
    # be the published one, so a version published in between can never answer for a word it
    # does not have (second review of chunk 411).
    async with session_factory() as db:
        row = await db.scalar(
            select(DictionaryMetric)
            .join(DictionaryTerm, (DictionaryTerm.metric_key == DictionaryMetric.metric_key)
                  & (DictionaryTerm.version == DictionaryMetric.version))
            .where(DictionaryTerm.term == normalise(words),
                   DictionaryMetric.status == PUBLISHED))
    return _metric(row) if row else None


async def published_metrics(*, session_factory: Callable = async_session) -> list[Metric]:
    """Every metric served now, by key. The dictionary is small: tens of metrics, not thousands."""
    async with session_factory() as db:
        rows = (await db.execute(select(DictionaryMetric)
                                 .where(DictionaryMetric.status == PUBLISHED)
                                 .order_by(DictionaryMetric.metric_key).limit(1000))).scalars()
        return [_metric(row) for row in rows]


async def glossary(*, customer_code: str, sites: tuple[str, ...],
                   session_factory: Callable = async_session) -> dict[str, tuple[str, ...]]:
    """The words of the published metrics this customer can be served at these sites: a
    published mapping approved for the served version covers at least one of them. A published
    word alone is not coverage (second review of step M).

    (tmp-live, BRI; fill_rate mapped for every site) -> {"metrics": ("Fill rate", ...)} ;
    (a customer with no mapping) -> {}
    """
    from app.persistence.models.business_dictionary import DictionaryMapping
    from sqlalchemy import exists, or_

    if not sites:
        return {}
    m = DictionaryMapping
    covered = exists().where(
        m.customer_code == customer_code, m.metric_key == DictionaryMetric.metric_key,
        m.metric_version == DictionaryMetric.version, m.status == PUBLISHED,
        or_(m.sites.is_(None), *[m.sites.contains([site]) for site in sites]))
    async with session_factory() as db:
        rows = (await db.execute(select(DictionaryMetric).where(
            DictionaryMetric.status == PUBLISHED, covered)
            .order_by(DictionaryMetric.metric_key).limit(1000))).scalars().all()
    words: list[str] = []
    for row in rows:
        # the id too, as the resolver accepts it (third review of step M)
        words += [row.metric_key, row.name, *(row.aliases or ())]
    return {"metrics": tuple(dict.fromkeys(words))} if words else {}


async def grant_publisher(principal: str, *, scope: str, granted_by: str, now: datetime,
                          session_factory: Callable = async_session) -> None:
    """Give a person the Data Publisher role for a scope ("*" or one customer code)."""
    async with session_factory() as db:
        if await has_grant(db, principal, scope):
            return
        db.add(DictionaryRoleGrant(principal=principal, role=PUBLISHER, scope=scope,
                                   granted_by=granted_by, granted_at=now))
        await db.commit()


async def revoke_publisher(principal: str, *, scope: str, now: datetime,
                           session_factory: Callable = async_session) -> None:
    """End a person's Data Publisher grant for a scope; the row stays for the audit trail."""
    async with session_factory() as db:
        await db.execute(update(DictionaryRoleGrant).where(
            DictionaryRoleGrant.principal == principal, DictionaryRoleGrant.role == PUBLISHER,
            DictionaryRoleGrant.scope == scope, DictionaryRoleGrant.revoked_at.is_(None))
            .values(revoked_at=now))
        await db.commit()


def _check_draft(draft: MetricDraft) -> None:
    """Refuse a draft whose builder or output the code does not have, or with no key or name."""
    if not draft.key or not draft.name.strip():
        raise DictionaryError("a metric needs a key and a name")
    outputs = BUILDERS.get(draft.builder)
    if outputs is None:
        raise DictionaryError(f"builder {draft.builder!r} is not one of {sorted(BUILDERS)}")
    if draft.output not in outputs:
        raise DictionaryError(f"output {draft.output!r} is not one of {draft.builder}'s {outputs}")


async def _check_aliases_free(db: AsyncSession, draft: MetricDraft) -> None:
    """Refuse words that already name another published metric."""
    mine = _words_of_draft(draft)
    rows = (await db.execute(select(DictionaryMetric).where(
        DictionaryMetric.status == PUBLISHED, DictionaryMetric.metric_key != draft.key))).scalars()
    for row in rows:
        taken = mine & _words_of(_metric(row))
        if taken:
            raise DictionaryError(f"{sorted(taken)} already name the published metric "
                                  f"{row.metric_key}")


async def _require_publisher(db: AsyncSession, principal: str) -> None:
    """Refuse anyone without a shared Data Publisher grant: every definition here is shared."""
    if not await has_grant(db, principal, SHARED):
        raise NotAPublisher(f"{principal} holds no shared Data Publisher grant")


async def has_grant(db: AsyncSession, principal: str, scope: str) -> bool:
    """Whether the person holds a live Data Publisher grant for exactly this scope."""
    return await db.scalar(select(DictionaryRoleGrant.id).where(
        DictionaryRoleGrant.principal == principal, DictionaryRoleGrant.role == PUBLISHER,
        DictionaryRoleGrant.scope == scope, DictionaryRoleGrant.revoked_at.is_(None))) is not None


async def _row(db: AsyncSession, key: str, number: int, *, lock: bool = False) -> DictionaryMetric:
    """The stored version; with `lock`, held until the transaction ends, so changes queue."""
    query = select(DictionaryMetric).where(
        DictionaryMetric.metric_key == key, DictionaryMetric.version == number)
    row = await db.scalar(query.with_for_update() if lock else query)
    if row is None:
        raise DictionaryError(f"no {key} v{number}")
    return row


async def _taken(key: str, words: list[str], session_factory: Callable) -> str:
    """Which of the version's words another published metric holds, for the refusal."""
    async with session_factory() as db:
        held = (await db.execute(select(DictionaryTerm.term, DictionaryTerm.metric_key).where(
            DictionaryTerm.term.in_(words), DictionaryTerm.metric_key != key))).all()
    return "; ".join(f"{term!r} already names {owner}" for term, owner in held) or "a word clash"


def _columns(draft: MetricDraft) -> dict:
    return {"name": draft.name, "counts": draft.counts, "grain": draft.grain,
            "window_rule": draft.window, "missing_data": draft.missing_data, "unit": draft.unit,
            "builder": draft.builder, "output": draft.output, "aliases": list(draft.aliases)}


def _metric(row: DictionaryMetric) -> Metric:
    return Metric(key=row.metric_key, version=row.version, status=row.status, name=row.name,
                  counts=row.counts, grain=row.grain, window=row.window_rule,
                  missing_data=row.missing_data, unit=row.unit, builder=row.builder,
                  output=row.output, aliases=tuple(row.aliases or ()),
                  approved_by=row.approved_by, published_by=row.published_by,
                  blocked_reason=row.blocked_reason)


def _words_of(metric: Metric) -> set[str]:
    return {normalise(w) for w in (metric.key, metric.name, *metric.aliases)}


def _words_of_draft(draft: MetricDraft) -> set[str]:
    return {normalise(w) for w in (draft.key, draft.name, *draft.aliases)}
