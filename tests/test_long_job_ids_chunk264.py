"""Chunk 264: a job id longer than 64 characters can be recorded everywhere a job id is kept.

Found live on 1 Dec 2026: the owner's invite claim never completed. The edge names a claim job
`claim:<directory id>:<object id>` (79 characters) and the consumer's run claim failed with
"value too long for type character varying(64)" on agent_runs.request_id, so every invite claim
since step 43 (23 Nov) died before reaching the backend's claim. The four columns that hold a
job id (agent_runs.request_id, agent_traces.request_id, audit_events.request_id,
teams_conversation_turns.job_id) now take 128.
"""
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import delete, inspect

from app.config.database import async_session, engine
from app.persistence.models.agent_run import AgentRun
from app.services.agent_runs import claims

CLAIM_JOB = ("claim:91829ad9-eac7-4dc7-b60d-d1ba665c8dfc:"
             "4dee4097-8b42-4fbf-888d-fd9c42170680")


async def test_a_claim_jobs_id_can_be_claimed_as_a_run():
    assert len(CLAIM_JOB) > 64
    async with async_session() as db:
        await db.execute(delete(AgentRun).where(AgentRun.request_id == CLAIM_JOB))
        claim = await claims.try_claim(db, request_id=CLAIM_JOB, customer_code="tmp-test",
                                       channel="teams", now=datetime.now(timezone.utc),
                                       stale_after=timedelta(minutes=10))
        await db.rollback()
    assert claim.outcome == "claimed"


@pytest.mark.parametrize("table, column", [
    ("agent_runs", "request_id"), ("agent_traces", "request_id"),
    ("audit_events", "request_id"), ("teams_conversation_turns", "job_id")])
async def test_every_column_holding_a_job_id_takes_128_characters(table, column):
    async with engine.connect() as conn:
        columns = await conn.run_sync(lambda c: inspect(c).get_columns(table))
    assert next(col for col in columns if col["name"] == column)["type"].length == 128
