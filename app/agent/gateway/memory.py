"""The gateway's side of conversation memory: remember a run's subject, offer the earlier ones.

After a run that read data the gateway hands its focus subject to the `SubjectStore` port.
Before the classifier scores the next question of the same conversation, the earlier subjects
are loaded and shortlisted. The store speaks plain rows, so the host adapter needs nothing
from this package. A store that fails is logged and never costs the person their answer; a
request without a conversation id (the web channel) is neither saved nor loaded.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any, Mapping

from app.agent.context.shortlist import Shortlist, shortlist
from app.agent.context.subjects import FocusSubject, subject_from_run
from app.agent.contracts import AgentRequest, ExecutionContext
from app.agent.gateway.ports import SubjectStore

logger = logging.getLogger(__name__)

#: how many earlier subjects are read back; about the last ten turns that read data
RECENT_SUBJECTS = 10
EMPTY = Shortlist(options=(), subjects=())


async def remember_subject(
    store: SubjectStore | None, context: ExecutionContext, request: AgentRequest, result: Any
) -> None:
    """Save what this run was about, when it was part of a conversation and read data.

    (a Teams run that called at_risk_vans(route="14")) -> one row with fields, no text ;
    (no conversation id, no data call, no store) -> nothing ; (the store raises) -> one log line
    """
    trace = getattr(result, "trace", None)
    if store is None or not request.conversation_id or trace is None:
        return
    subject = subject_from_run(
        request_id=context.request_id, site_id=request.site_id, asked_at=context.started_at,
        question=own_words(request), tool_calls=trace.tool_calls,
    )
    if subject is None:
        return
    try:
        await store.save(
            subject_row(
                subject, tenant=context.tenant, conversation_id=request.conversation_id,
                partition=request.memory_partition, user_id=context.principal.object_id,
            ),
            # The store notes which sites the run could read from this trusted scope, never
            # from a model's arguments, so that the subject is recalled only by someone who
            # still holds every one of them.
            data_scope=request.data_scope,
        )
    except Exception:  # noqa: BLE001 - memory must never cost the person their answer
        logger.exception("agent.subject_save_failed trace_id=%s", context.trace_id)


async def load_shortlist(
    store: SubjectStore | None, request: AgentRequest, *, now: datetime
) -> Shortlist:
    """The earlier subjects of this conversation that this question may refer to.

    (a conversation with 6 saved subjects) -> the 4 likeliest, as options for the classifier ;
    (no conversation id, no store, or the store raises) -> an empty shortlist
    """
    return shortlist(await load_subjects(store, request), question=own_words(request), now=now)


async def load_subjects(store: SubjectStore | None, request: AgentRequest) -> list[FocusSubject]:
    """Every earlier subject of this conversation the person may recall today, newest first.

    (a conversation with 6 saved subjects, one of a site since lost) -> the other 5 ;
    (no conversation id, no store, or the store raises) -> []
    """
    if store is None or not request.conversation_id:
        return []
    try:
        # The store rechecks today's access with the request's own data scope, so a subject
        # that covers a site the person lost is never read back, not even as one line.
        rows = await store.recent(
            tenant=request.tenant, conversation_id=request.conversation_id,
            partition=request.memory_partition, data_scope=request.data_scope,
            limit=RECENT_SUBJECTS,
        )
        return [subject_from_row(row) for row in rows]
    except Exception:  # noqa: BLE001 - memory must never cost the person their answer
        logger.exception("agent.subject_load_failed request_id=%s", request.request_id)
        return []


def own_words(request: AgentRequest) -> str:
    """The person's own message. The channel appends a scope note and may frame the text, and
    words the backend wrote must never count as the person naming something."""
    return request.asked_text if request.asked_text is not None else request.text


def subject_row(
    subject: FocusSubject, *, tenant: str, conversation_id: str, partition: str, user_id: str
) -> dict[str, Any]:
    """The subject as the plain row the store keeps.

    (FocusSubject(id="s1", ...), tenant="acme", ...) -> {"tenant": "acme", "subject_id": "s1", ...}
    """
    return {
        "tenant": tenant, "conversation_id": conversation_id, "partition": partition,
        "user_id": user_id, "request_id": subject.request_id, "subject_id": subject.id,
        "site_id": subject.site_id, "asked_at": subject.asked_at,
        "fields": dict(subject.fields), "sources": dict(subject.sources),
        "provenance": subject.provenance,
    }


def subject_from_row(row: Mapping[str, Any]) -> FocusSubject:
    """A stored row as a subject again; the inverse of `subject_row`."""
    return FocusSubject(
        id=row["subject_id"], request_id=row["request_id"], site_id=row["site_id"],
        asked_at=row["asked_at"], fields=dict(row["fields"]), sources=dict(row["sources"]),
    )
