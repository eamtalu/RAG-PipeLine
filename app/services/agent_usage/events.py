"""The Postgres usage log: one row per agent run in `agent_usage_events`.

The gateway hands over a plain row (`app/agent/gateway/usage_log.py` `usage_event_row`), so this
module imports nothing from the agent package. `record` is one insert in its own short session;
`purge_once` is what the retention loop calls.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, Callable, Mapping

from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.persistence.models.agent_usage_event import AgentUsageEvent

PURGE_BATCH = 5000
#: the row's keys that are stored under the same column name
SAME_NAME = (
    "request_id", "run_id", "parent_run_id", "user_id", "role_code", "site_id", "task", "agent",
    "tier", "started_at", "latency_ms", "outcome", "nudges", "escalations", "tool_rounds",
    "input_tokens", "output_tokens", "cost_usd",
)


class PostgresUsageLog:
    """Writes each run's usage record once; a repeated run id changes nothing."""

    def __init__(self, session_factory: Callable[[], AsyncSession]):
        self._session_factory = session_factory

    async def record(self, row: Mapping[str, Any]) -> None:
        """Store one run's usage record.

        ({"run_id": "r1", "tenant": "acme", ...}) -> one row for acme ; the same run id again ->
        still one row
        """
        values = {name: row[name] for name in SAME_NAME}
        values.update(customer_code=row["tenant"], model_calls=[dict(c) for c in row["model_calls"]])
        async with self._session_factory() as db:
            # A redelivered job may finish the same run twice; the first record stands.
            await db.execute(
                pg_insert(AgentUsageEvent).values(**values)
                .on_conflict_do_nothing(index_elements=[AgentUsageEvent.run_id])
            )
            await db.commit()

    async def purge_once(self, *, now: datetime, retention_days: int) -> int:
        """Delete one batch of records older than the retention; how many went (0 = none left).

        (now, 90) with one record of 91 days and one of 89 -> 1 ; called again -> 0
        """
        cutoff = now - timedelta(days=retention_days)
        async with self._session_factory() as db:
            old = (select(AgentUsageEvent.id).where(AgentUsageEvent.started_at < cutoff)
                   .limit(PURGE_BATCH).scalar_subquery())
            result = await db.execute(delete(AgentUsageEvent).where(AgentUsageEvent.id.in_(old)))
            await db.commit()
        return int(result.rowcount or 0)
