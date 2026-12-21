"""The Postgres subject store: one row per run that read data, in `agent_focus_subjects`.

The gateway hands over and takes back plain rows (`app/agent/gateway/memory.py` `subject_row`),
so this module imports nothing from the agent package.

"All sites" is a view, not a list. So saving notes the sites the run could really read, from
its trusted data scope, and reading back returns a subject only to a scope that still holds
every one of them. A supervisor who asked on All sites while holding Brighton and London, and
then lost Brighton, does not get that subject back: it may name a Brighton route.

A site id alone does not say which warehouse it is. Under another enabled company the same id
is another warehouse, and a person in Test reads another data space. So a subject is also bound
to the data space and the company its run read in, and is recalled only inside the same ones.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, Callable, Mapping

from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.persistence.models.agent_focus_subject import AgentFocusSubject

PURGE_BATCH = 5000
#: rows read per subject wanted, so that a few hidden ones do not leave the shortlist short
READ_AHEAD = 4


class PostgresSubjectStore:
    """Keeps each run's focus subject once and reads a conversation's newest ones back."""

    def __init__(self, session_factory: Callable[[], AsyncSession]):
        self._session_factory = session_factory

    async def save(self, row: Mapping[str, Any], *, data_scope: Any) -> None:
        """Store one subject with the sites its run could read.

        ({"request_id": "r1", ...}, a scope with Brighton selected) -> one row covering BRI ;
        the same request again -> still one row ; (no scope, or a closed one) -> nothing
        """
        covered = _covered_by(data_scope)
        if covered is None:
            return
        sites, covers_every_site = covered
        values = dict(
            request_id=row["request_id"], subject_id=row["subject_id"],
            customer_code=row["tenant"], conversation_id=row["conversation_id"],
            partition=row["partition"], sender_object_id=row["user_id"], site_id=row["site_id"],
            asked_at=row["asked_at"], fields=dict(row["fields"]), sources=dict(row["sources"]),
            provenance=row["provenance"], data_space=data_scope.customer_code,
            company=data_scope.company, covered_sites=sites,
            covers_every_site=covers_every_site,
        )
        async with self._session_factory() as db:
            # A redelivered job may finish the same run twice; the first subject stands.
            await db.execute(
                pg_insert(AgentFocusSubject).values(**values)
                .on_conflict_do_nothing(index_elements=[AgentFocusSubject.request_id])
            )
            await db.commit()

    async def recent(
        self, *, tenant: str, conversation_id: str, partition: str, data_scope: Any, limit: int
    ) -> list[dict[str, Any]]:
        """The conversation's newest subjects this scope may recall today, newest first.

        (London selected; subjects covering BRI, LON, and BRI+LON) -> the LON one only ;
        (no scope, or a closed one) -> []
        """
        # Step 1: A scope that reads nothing recalls nothing, and no query is made for it.
        if data_scope is None or data_scope.is_closed:
            return []
        async with self._session_factory() as db:
            found = (await db.execute(
                select(AgentFocusSubject)
                .where(AgentFocusSubject.customer_code == tenant,
                       AgentFocusSubject.conversation_id == conversation_id,
                       AgentFocusSubject.partition == partition)
                .order_by(AgentFocusSubject.asked_at.desc())
                .limit(limit * READ_AHEAD)
            )).scalars().all()
        # Step 2: Check each subject against today's scope before it leaves this module,
        # because the check must come before the subject can reach a model, not only when a
        # tool later refuses to fetch the figures.
        return [
            _as_row(s) for s in found
            if (s.data_space, s.company) == (data_scope.customer_code, data_scope.company)
            and may_recall(data_scope, s.covered_sites, covers_every_site=s.covers_every_site)
        ][:limit]

    async def purge_once(self, *, now: datetime, retention_days: int) -> int:
        """Delete one batch of subjects older than the retention; how many went (0 = none left).

        (now, 30) with one subject of 31 days and one of 29 -> 1 ; called again -> 0
        """
        cutoff = now - timedelta(days=retention_days)
        async with self._session_factory() as db:
            old = (select(AgentFocusSubject.id).where(AgentFocusSubject.asked_at < cutoff)
                   .limit(PURGE_BATCH).scalar_subquery())
            result = await db.execute(
                delete(AgentFocusSubject).where(AgentFocusSubject.id.in_(old)))
            await db.commit()
        return int(result.rowcount or 0)


def _covered_by(scope: Any) -> tuple[list[str], bool] | None:
    """The sites a run under this scope could read, and whether that was every site of the
    customer; None when nothing can be said, so nothing is saved.

    (Brighton selected) -> (["BRI"], False) ; (All sites, holding BRI and LON) ->
    (["BRI", "LON"], False) ; (every site of the customer) -> ([], True) ; (closed, none) -> None
    """
    if scope is None or scope.is_closed:
        return None
    if scope.selected_site:
        return [scope.selected_site], False
    if scope.all_sites:
        return [], True
    return sorted(scope.site_ids), False


def may_recall(scope: Any, covered_sites: list[str], *, covers_every_site: bool) -> bool:
    """Whether today's scope holds every site a saved subject covers. The caller has already
    checked that the subject was read in the same data space and company.

    (London selected; a subject covering LON) -> True ; (the same; one covering BRI and LON)
    -> False, a selected site shows only its own ; (All sites holding LON; one covering BRI
    and LON) -> False, Brighton was lost ; (every site of the customer) -> True
    """
    if scope.selected_site:
        return not covers_every_site and covered_sites == [scope.selected_site]
    if scope.all_sites:
        return True
    return not covers_every_site and bool(covered_sites) and set(covered_sites) <= set(scope.site_ids)


def _as_row(subject: AgentFocusSubject) -> dict[str, Any]:
    """A stored subject in the shape the gateway handed it over in."""
    return {
        "tenant": subject.customer_code, "conversation_id": subject.conversation_id,
        "partition": subject.partition, "user_id": subject.sender_object_id,
        "request_id": subject.request_id, "subject_id": subject.subject_id,
        "site_id": subject.site_id, "asked_at": subject.asked_at,
        "fields": dict(subject.fields), "sources": dict(subject.sources),
        "provenance": subject.provenance,
    }
