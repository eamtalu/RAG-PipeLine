"""The Postgres choice store: open clarification cards in `agent_pending_choices`.

The gateway hands over a plain row (`app/agent/gateway/choices.py` `open_choice`), so this
module imports nothing from the agent package. `claim` is what makes a card usable once: one
UPDATE that only matches an open, unexpired card of the same person, conversation and view,
so two presses, or two devices, cannot both win.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Callable, Mapping

from sqlalchemy import delete, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.persistence.models.agent_pending_choice import AgentPendingChoice

PURGE_BATCH = 5000


class PostgresChoiceStore:
    """Keeps open clarification cards and lets each be claimed exactly once."""

    def __init__(self, session_factory: Callable[[], AsyncSession]):
        self._session_factory = session_factory

    async def open(self, row: Mapping[str, Any], *, data_scope: Any) -> None:
        """Store one open card with the view it was asked in.

        (a card row, a scope with Brighton selected under company 701) -> one row ;
        (no scope, or a closed one) -> nothing, so nothing can be claimed later
        """
        if data_scope is None or data_scope.is_closed:
            return
        values = dict(
            choice_id=row["choice_id"], customer_code=row["tenant"],
            conversation_id=row["conversation_id"], partition=row["partition"],
            sender_object_id=row["user_id"], site_id=row["site_id"],
            data_space=data_scope.customer_code, company=data_scope.company,
            question=row["question"], subject_ids=list(row["subject_ids"]),
            decision=dict(row["decision"]), created_at=row["created_at"],
            expires_at=row["expires_at"],
        )
        async with self._session_factory() as db:
            await db.execute(
                pg_insert(AgentPendingChoice).values(**values)
                .on_conflict_do_nothing(index_elements=[AgentPendingChoice.choice_id])
            )
            await db.commit()

    async def claim(
        self, choice_id: str, subject_id: str, *, tenant: str, conversation_id: str,
        user_id: str, site_id: str | None, data_scope: Any, now: datetime,
    ) -> dict[str, Any] | None:
        """Use the card up and return what to continue with, or None when it may not be used.

        (the person's own open card, same view) -> {"question", "subject_id", "decision"} ;
        (a second press, another person, another site or company, expired, closed, or a
        subject that was not on the card) -> None, and the card is left as it was
        """
        if data_scope is None or data_scope.is_closed:
            return None
        # Step 1: One UPDATE decides the winner, so two presses can never both continue: the
        # row is matched only while it is open, and closing it is part of the same statement.
        async with self._session_factory() as db:
            claimed = (await db.execute(
                update(AgentPendingChoice)
                .where(
                    AgentPendingChoice.choice_id == choice_id,
                    AgentPendingChoice.customer_code == tenant,
                    AgentPendingChoice.conversation_id == conversation_id,
                    AgentPendingChoice.sender_object_id == user_id,
                    AgentPendingChoice.closed_at.is_(None),
                    AgentPendingChoice.expires_at > now,
                    # the view must be the one the card was asked in
                    AgentPendingChoice.site_id.is_not_distinct_from(site_id),
                    AgentPendingChoice.data_space == data_scope.customer_code,
                    AgentPendingChoice.company.is_not_distinct_from(data_scope.company),
                    # only a subject that was really on the card
                    AgentPendingChoice.subject_ids.contains([subject_id]),
                )
                .values(closed_at=now)
                .returning(AgentPendingChoice.question, AgentPendingChoice.decision)
            )).first()
            await db.commit()
        if claimed is None:
            return None
        return {"question": claimed.question, "subject_id": subject_id,
                "decision": dict(claimed.decision)}

    async def close_open(self, *, tenant: str, conversation_id: str, partition: str) -> None:
        """Close every card still open in the conversation.

        (a conversation with one open card) -> it can no longer be claimed
        """
        async with self._session_factory() as db:
            await db.execute(
                update(AgentPendingChoice)
                .where(AgentPendingChoice.customer_code == tenant,
                       AgentPendingChoice.conversation_id == conversation_id,
                       AgentPendingChoice.partition == partition,
                       AgentPendingChoice.closed_at.is_(None))
                .values(closed_at=AgentPendingChoice.created_at)
            )
            await db.commit()

    async def purge_once(self, *, now: datetime) -> int:
        """Delete one batch of expired cards; how many went (0 = none left).

        (now) with one card expired an hour ago and one still open -> 1 ; called again -> 0
        """
        async with self._session_factory() as db:
            old = (select(AgentPendingChoice.id).where(AgentPendingChoice.expires_at < now)
                   .limit(PURGE_BATCH).scalar_subquery())
            result = await db.execute(
                delete(AgentPendingChoice).where(AgentPendingChoice.id.in_(old)))
            await db.commit()
        return int(result.rowcount or 0)
