"""Chunk 276: Stage 2 saves a transaction of any size, all or nothing.

Found live on 5 Oct 2026 (tmp-test): a "Bulk Pick (Main)" `ListPickLinesByUser` transaction grew to
about 10,779 entries, and every regroup of its window failed with asyncpg's "the number of query
arguments cannot exceed 32767". `assignments.write` sent every row in one INSERT at 5 values a row,
so anything above 6,553 entries could never be saved; 17,042 entries were left with no transaction
and the reconciliation check has reported them ever since.

The fix saves in batches inside the caller's transaction. A failing batch aborts that transaction,
so nothing of it is saved: not the earlier batches, and not the caller's other work.
"""

import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import delete, func, select

from app.config.database import async_session
from app.persistence.models.job import Job
from app.persistence.models.log_entry import LogEntry, LogEntryType
from app.persistence.models.log_entry_assignment import LogEntryAssignment
from app.persistence.models.log_transaction import LogTransaction
from app.services.mnp_log_ingestion.pipeline import assignments as A
from app.services.mnp_log_ingestion.pipeline import derive_transactions as d

CC = "TEST_CHUNK276"
#: asyncpg refuses more than 32,767 values in one statement; at 5 values a row that is 6,553 rows.
ABOVE_THE_LIMIT = 6_554
#: The size the live transaction reached on 5 Oct.
LIVE_SIZE = 10_779


async def _wipe() -> None:
    async with async_session() as s:
        for model in (LogEntryAssignment, LogEntry, LogTransaction, Job):
            await s.execute(delete(model).where(model.customer_code == CC))
        await s.commit()


@pytest.fixture(autouse=True)
async def clean():
    await _wipe()
    yield
    await _wipe()


def _start() -> datetime:
    # A recent instant, so the daily partitions it lands in exist on every test database
    return datetime.now(timezone.utc).replace(microsecond=0) - timedelta(hours=3)


def _unsaved_entries(n: int, start: datetime) -> list[LogEntry]:
    # `write` reads only id and timestamp, and the assignment table has no foreign key to entries
    return [LogEntry(id=uuid.uuid4(), timestamp=start + timedelta(milliseconds=i)) for i in range(n)]


async def _assignments() -> list[LogEntryAssignment]:
    async with async_session() as s:
        return (await s.execute(select(LogEntryAssignment)
                                .where(LogEntryAssignment.customer_code == CC)
                                .order_by(LogEntryAssignment.seq))).scalars().all()


async def test_stage2_saves_one_transaction_above_the_limit_in_full():
    # Step 1: 7,000 entries a millisecond apart, which Stage 2 groups into ONE transaction
    start = _start()
    async with async_session() as s:
        job = Job(customer_code=CC, filename="t.log", storage_key="k")
        s.add(job)
        await s.flush()
        s.add_all([LogEntry(id=uuid.uuid4(), customer_code=CC, job_id=job.id,
                            entry_hash=uuid.uuid4().hex, source_file="t.log", line_number=i + 1,
                            timestamp=start + timedelta(milliseconds=i),
                            entry_type=LogEntryType.info, raw_body=f"line {i}")
                   for i in range(7_000)])
        await s.commit()

    # Step 2: the regroup must save it, rather than fail the whole window on every retry
    async with async_session() as s:
        await d.regroup_window(s, CC, start, start + timedelta(milliseconds=7_000), commit=True)

    async with async_session() as s:
        counts = (await s.execute(select(LogTransaction.entry_count)
                                  .where(LogTransaction.customer_code == CC))).scalars().all()
        assigned = await s.scalar(select(func.count()).select_from(LogEntryAssignment)
                                  .where(LogEntryAssignment.customer_code == CC))
    assert counts == [7_000]
    assert assigned == 7_000


async def test_write_saves_every_row_of_the_live_sized_transaction_in_order():
    entries = _unsaved_entries(LIVE_SIZE, _start())
    txn = uuid.uuid4()
    async with async_session() as s:
        assert await A.write(s, transaction_id=txn, entries=entries, customer_code=CC) == LIVE_SIZE
        await s.commit()

    rows = await _assignments()
    assert [r.entry_id for r in rows] == [e.id for e in entries]
    assert [r.seq for r in rows] == list(range(LIVE_SIZE))
    assert {r.transaction_id for r in rows} == {txn}


async def test_a_failing_later_batch_fails_the_callers_whole_transaction(monkeypatch):
    # Step 1: two entries already belong to an earlier grouping, which must survive untouched
    monkeypatch.setattr(A, "MAX_ROWS_PER_INSERT", 3)
    entries = _unsaved_entries(9, _start())
    earlier = uuid.uuid4()
    async with async_session() as s:
        await A.write(s, transaction_id=earlier, entries=entries[:2], customer_code=CC)
        await s.commit()

    # Step 2: in ONE transaction, as a regroup does: other work first (here, assigning entries 7-8),
    # then a write whose SECOND batch carries the same entry twice, which Postgres refuses inside
    # one upsert - so the first batch has already overwritten entries 0-1 when the error comes
    other, regrouped = uuid.uuid4(), uuid.uuid4()
    batches = entries[:4] + [entries[3]] + entries[5:7]
    async with async_session() as s:
        await A.write(s, transaction_id=other, entries=entries[7:], customer_code=CC)
        with pytest.raises(Exception, match="cannot affect row a second time"):
            await A.write(s, transaction_id=regrouped, entries=batches, customer_code=CC)
        # the worst caller: swallows the error and tries to commit whatever is left
        try:
            await s.commit()
        except Exception:
            await s.rollback()

    rows = await _assignments()
    assert [(r.entry_id, r.transaction_id) for r in rows] == [
        (entries[0].id, earlier), (entries[1].id, earlier)], "part of a failed transaction was saved"


async def test_the_batch_size_stays_inside_the_driver_limit():
    values_per_row = 5   # entry_id, entry_ts, transaction_id, seq, customer_code
    assert A.MAX_ROWS_PER_INSERT * values_per_row <= 32_767
    assert ABOVE_THE_LIMIT * values_per_row > 32_767
