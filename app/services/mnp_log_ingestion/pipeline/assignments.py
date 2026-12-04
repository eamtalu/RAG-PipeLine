"""Persistence for `log_entry_assignment` — which transaction currently owns each raw entry.

This module holds ONLY the storage concern. Deciding which entries belong together is Stage 2's
grouping algorithm (`derive_transactions._group`); recording that decision is here. Keeping them
apart is what lets the grouping logic stay untouched while the storage shape changes underneath it.

Every function is deliberately small, single-purpose, and takes an explicit session so the caller
controls the transaction boundary. Stage 2 needs delete + insert to commit atomically inside one
window rebuild, which is only possible if this module never commits on its own.

Background: Stage 2 used to write the grouping result back onto `log_entries` and clear it again via
an ON DELETE SET NULL cascade. Because `transaction_id` was indexed, every rewrite touched the heap
and the index, and the unsealed tail is regrouped many times before it seals — 105.8M updates at 0.0%
HOT in production. Moving the assignment here makes the raw table insert-only.
"""

import uuid
from typing import Sequence

from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.persistence.models.log_entry import LogEntry
from app.persistence.models.log_entry_assignment import LogEntryAssignment
from app.services.mnp_log_ingestion.pipeline.time_bounds import UtcWindow

#: Rows per INSERT. asyncpg refuses more than 32,767 values in one statement and a row carries 5, so
#: one INSERT could never save a transaction above 6,553 entries (chunk 276: a 10,779-entry Bulk Pick
#: failed its window on every retry). 5,000 rows is 25,000 values, with room for a sixth column.
MAX_ROWS_PER_INSERT = 5_000


def is_unassigned():
    """Predicate: this entry has no current assignment.

    Replaces `LogEntry.transaction_id IS NULL` as the "needs grouping" signal. Returned as a
    predicate rather than a full query so callers keep their own window bounds — every use MUST stay
    time-scoped, because a whole-table anti-join over an append-only table does not scale.
    """
    return ~select(LogEntryAssignment.entry_id).where(
        LogEntryAssignment.entry_id == LogEntry.id
    ).exists()


def belongs_to_transaction(transaction_id: uuid.UUID):
    """Predicate: this entry is currently assigned to `transaction_id`.

    Replaces `LogEntry.transaction_id == ?` as a filter on an entry query. Returned as a predicate so
    callers can combine it with their own conditions.
    """
    return select(LogEntryAssignment.entry_id).where(
        LogEntryAssignment.entry_id == LogEntry.id,
        LogEntryAssignment.transaction_id == transaction_id,
    ).exists()


async def write(db: AsyncSession, *, transaction_id: uuid.UUID,
                entries: Sequence[LogEntry], customer_code: str) -> int:
    """Record `entries` as belonging to `transaction_id`, in the order given (seq = index).

    Takes the ENTRIES rather than their ids because each row also stores `entry_ts`, copied from the
    entry's own timestamp. Passing the entry guarantees the two agree by construction; passing ids
    plus a parallel list of timestamps would let them drift, and re-reading the timestamps here would
    be a database round-trip for something the caller already holds.

    Upserts on (entry_id, entry_ts): a regroup rebuilds the same window with the same deterministic
    transaction id, so re-writing an existing assignment must REPLACE it rather than raise. The
    newest grouping wins.

    Saved in batches of `MAX_ROWS_PER_INSERT`, all inside the caller's transaction, which is what
    keeps it all or nothing: Postgres aborts that transaction at the first failing batch, so neither
    the earlier batches nor the caller's other work in it (the regroup's deletes and new
    transactions) can be committed. A savepoint here would break that, by leaving the transaction
    usable so a caller that commits anyway saves transactions with no assignments.

    Does not commit — the caller owns the transaction boundary.
    """
    if not entries:
        return 0
    rows = [{"entry_id": e.id, "entry_ts": e.timestamp, "transaction_id": transaction_id,
             "seq": i, "customer_code": customer_code}
            for i, e in enumerate(entries)]
    # Batches small enough for the driver, because one INSERT could not hold more than 6,553 rows;
    # never committed or savepointed here, so a failing batch fails the caller's whole transaction
    for start in range(0, len(rows), MAX_ROWS_PER_INSERT):
        await db.execute(_upsert(rows[start:start + MAX_ROWS_PER_INSERT]))
    return len(rows)


def _upsert(rows: list[dict]):
    """One INSERT of these assignment rows, replacing an entry's earlier assignment (newest wins).

    (3 rows) -> INSERT ... ON CONFLICT (entry_id, entry_ts) DO UPDATE ; the caller executes it
    """
    stmt = pg_insert(LogEntryAssignment).values(rows)
    return stmt.on_conflict_do_update(
        constraint="uq_log_entry_assignment_entry",
        set_={"transaction_id": stmt.excluded.transaction_id,
              "seq": stmt.excluded.seq,
              "customer_code": stmt.excluded.customer_code},
    )


async def delete_for_transactions(db: AsyncSession,
                                  transaction_ids: list[uuid.UUID]) -> int:
    """Drop the assignments of the given transactions. Returns the number removed.

    This is the explicit replacement for relying on `ON DELETE SET NULL` to clear the raw rows.
    `regroup_window` deletes transactions and then re-selects unassigned entries in the SAME
    transaction with no intermediate commit, so the clearing must be visible to that re-select.
    Calling this alongside the transaction delete keeps identical MVCC visibility, while stating the
    intent in code instead of inferring it from a cascade.
    """
    if not transaction_ids:
        return 0
    res = await db.execute(delete(LogEntryAssignment).where(
        LogEntryAssignment.transaction_id.in_(transaction_ids)))
    return res.rowcount or 0


async def delete_for_customer(db: AsyncSession, customer_code: str | None) -> int:
    """Drop every assignment for one tenant, or for ALL tenants when `customer_code` is None.

    The None case mirrors `regroup_all`, which rebuilds every transaction from scratch and so must
    clear every assignment. Kept explicit rather than defaulted, because "delete everything" should
    never be something a caller reaches by omission.

    Does not commit — the caller owns the transaction boundary.
    """
    stmt = delete(LogEntryAssignment)
    if customer_code is not None:
        stmt = stmt.where(LogEntryAssignment.customer_code == customer_code)
    res = await db.execute(stmt)
    return res.rowcount or 0


async def delete_for_entries(db: AsyncSession, entry_ids: list[uuid.UUID]) -> int:
    """Drop the assignments of the given entries.

    Used where ENTRIES are deleted directly (the date-range delete), which the transaction-side
    cleanup would miss: the transaction survives, but its entries are gone, leaving assignments that
    reference rows which no longer exist.
    """
    if not entry_ids:
        return 0
    res = await db.execute(delete(LogEntryAssignment).where(
        LogEntryAssignment.entry_id.in_(entry_ids)))
    return res.rowcount or 0


async def load_seq_by_entry(db: AsyncSession,
                            transaction_ids: list[uuid.UUID]) -> dict[uuid.UUID, int]:
    """`{entry_id: seq}` for the given transactions — one bulk query, not one per entry.

    Readers need the position to order a transaction's timeline; this is what replaces reading
    `LogEntry.seq` directly.
    """
    if not transaction_ids:
        return {}
    rows = (await db.execute(
        select(LogEntryAssignment.entry_id, LogEntryAssignment.seq).where(
            LogEntryAssignment.transaction_id.in_(transaction_ids))
    )).all()
    return {entry_id: seq for entry_id, seq in rows}


async def load_transaction_by_entry(db: AsyncSession,
                                    entry_ids: list[uuid.UUID]) -> dict[uuid.UUID, uuid.UUID]:
    """`{entry_id: transaction_id}` for entries that have one.

    The inverse of `load_seq_by_entry`, for list endpoints that show which transaction each entry
    belongs to. One bulk query for a page of entries rather than one per row. Entries with no
    assignment are simply absent from the result — the caller reports them as unassigned.
    """
    if not entry_ids:
        return {}
    rows = (await db.execute(
        select(LogEntryAssignment.entry_id, LogEntryAssignment.transaction_id).where(
            LogEntryAssignment.entry_id.in_(entry_ids))
    )).all()
    return {entry_id: txn_id for entry_id, txn_id in rows}


def owners_in_window_stmt(customer_code: str, window: UtcWindow | None):
    """The SELECT behind `load_owners_in_window`, separated so a test can EXPLAIN it.

    The `entry_ts` predicate is the whole point and is not interchangeable with an equivalent filter
    on `transaction_id`. `entry_ts` is the PARTITION KEY, so bounding it prunes at PLAN time; without
    it the planner opens every partition and plans an index scan into each. Measured on production:

        transaction_id IN (...)             planning 109.1 ms, execution 4.98 ms
        customer_code + entry_ts window     planning  23.3 ms, execution 0.50 ms

    Planning dominated the first shape by 22x. Restricting to the transactions actually being rebuilt
    is done afterwards, in memory, by `Continuity.owner_of`.

    `include_null` because an entry whose timestamp did not parse has a NULL `entry_ts` and lives in
    the default partition. A range predicate is FALSE for NULL, so without this branch those entries
    would drop out of the map and silently lose their identity - the same trap `_existing_ids_stmt`
    documents on the transaction side.
    """
    stmt = select(LogEntryAssignment.entry_id, LogEntryAssignment.transaction_id).where(
        LogEntryAssignment.customer_code == customer_code)
    if window is not None:
        stmt = stmt.where(window.covers(LogEntryAssignment.entry_ts, include_null=True))
    return stmt


async def load_owners_in_window(db: AsyncSession, customer_code: str,
                                window: UtcWindow | None) -> dict[uuid.UUID, uuid.UUID]:
    """`{entry_id: transaction_id}` for every assigned entry in the window - ONE bulk query.

    The sibling of `load_transaction_by_entry`, keyed by a time window rather than a list of entry
    ids, because `regroup_window` needs this BEFORE it knows which entries it will re-read. Reading it
    afterwards would return an empty map: the delete it precedes destroys exactly these rows.

    A single query, never one per entry or per transaction. An N+1 here would cost more than
    everything else the rebuild does put together.
    """
    rows = (await db.execute(owners_in_window_stmt(customer_code, window))).all()
    return {entry_id: txn_id for entry_id, txn_id in rows}


def entries_stmt(transaction_ids: list[uuid.UUID], *, limit: int,
                 window: UtcWindow | None):
    """The SELECT behind `load_entries`, as a statement.

    Separated from the execution so the shape of the query — specifically whether the partition-key
    predicate reached BOTH tables — can be asserted with EXPLAIN in a test rather than inferred.
    """
    stmt = (
        select(LogEntry, LogEntryAssignment.transaction_id, LogEntryAssignment.seq)
        .join(LogEntryAssignment, LogEntryAssignment.entry_id == LogEntry.id)
        .where(LogEntryAssignment.transaction_id.in_(transaction_ids))
    )
    if window is not None:
        # Both sides: `log_entry_assignment` is partitioned on `entry_ts` and `log_entries` on
        # `timestamp`, and the join key is `entry_id`, which PostgreSQL cannot turn into either one.
        # Bounding only one table still opens all 60 partitions of the other to resolve the join.
        #
        # NULLs are included on purpose. `entry_ts` is a copy of the entry's own timestamp, so an
        # entry that had no parsable timestamp carries NULL on both sides and lands in the DEFAULT
        # partition; a plain range predicate is FALSE for NULL and would drop it from the rendered
        # transaction silently. A window derived from `started_at`/`ended_at` cannot tell whether
        # such an entry exists — those are computed from the timestamps that DO parse — so the
        # branch is unconditional rather than guessed at.
        stmt = stmt.where(
            window.covers(LogEntryAssignment.entry_ts, include_null=True),
            window.covers(LogEntry.timestamp, include_null=True),
        )
    return stmt.order_by(LogEntryAssignment.transaction_id, LogEntryAssignment.seq).limit(limit)


async def load_entries(db: AsyncSession, transaction_ids: list[uuid.UUID], *,
                       limit: int, window: UtcWindow | None = None,
                       ) -> list[tuple[LogEntry, uuid.UUID, int]]:
    """`(entry, owning transaction_id, seq)` for the given transactions, in (transaction, seq) order.

    Readers need all three together — the row to render, which transaction to group it under, and
    where it sits in that transaction — so this returns them in one query instead of making callers
    re-derive the grouping from a column on LogEntry.

    `limit` is applied in SQL, not after materialising: the feed caps how many entries it will render
    and must not load an unbounded set to find that out.

    `window` is the partition bound, and callers are expected to pass one — it is optional only so a
    transaction with no timestamps at all (no derivable window) still returns its entries instead of
    none. Derive it with `time_bounds.from_instants` over the transactions' own `started_at` /
    `ended_at`: those are the min and max of the entry timestamps, so the window is exact by
    construction and cannot exclude an entry that belongs to the transaction.
    """
    if not transaction_ids:
        return []
    rows = (await db.execute(entries_stmt(transaction_ids, limit=limit, window=window))).all()
    return [(entry, txn_id, seq) for entry, txn_id, seq in rows]


async def entry_ids_for_transactions(db: AsyncSession,
                                     transaction_ids: list[uuid.UUID]) -> list[uuid.UUID]:
    """Entry ids belonging to the given transactions, in (transaction, seq) order.

    Ordered here rather than by the caller so the index `(transaction_id, seq)` does the work.
    """
    if not transaction_ids:
        return []
    return list((await db.execute(
        select(LogEntryAssignment.entry_id)
        .where(LogEntryAssignment.transaction_id.in_(transaction_ids))
        .order_by(LogEntryAssignment.transaction_id, LogEntryAssignment.seq)
    )).scalars().all())
