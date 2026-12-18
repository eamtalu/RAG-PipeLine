# remote_fetcher.py — pull remote log bytes over SFTP and hand them to ingestion.
#
#   It reads bytes from a LogSshSource's Windows Server and hands each newline-aligned chunk to
#   ingestion, exactly like the upload/scan/watcher paths do.
#
#   This module does NOT stitch. Stage 1 writes a log_regroup_pending ticket in the same transaction
#   as its entries, and the stitch worker (app/services/workers/log_stitch_worker.py) owns draining
#   that queue. Transport has no business knowing Stage 2 exists.
#
#   Modes (see LogSshFetchMode):
#     - incremental : per-file byte tail (checkpointed) — the poller's mode.
#     - timestamp   : ensure coverage from a requested time; only touches the servers if Postgres
#                     doesn't already cover it, then pulls files whose mtime could contain it.
#     - full        : re-pull every matching file whole (first sync / repair).
#
#   Correctness rests on the existing entry_hash content dedup (Stage 1): re-pulling overlapping
#   bytes never duplicates rows, so the byte checkpoint is a bandwidth optimisation, not a
#   correctness dependency.

import asyncio
import hashlib
import logging
import re
import zlib
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Awaitable, Callable
from uuid import UUID, uuid4

import asyncssh
from sqlalchemy import delete, func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.settings import settings
from app.config.database import async_session, engine

# Fixed namespace (classid) for the per-host fetch advisory lock. Uses the TWO-INT advisory-lock
# keyspace `pg_(try_)advisory_lock(classid, objid)`, which is disjoint from the single-bigint space
# Stage 2 stitching uses (`pg_advisory_xact_lock(hashtext(customer_code))`) — so the two locks can
# never collide or deadlock even on a hash tie. objid = hashtext("host:port").
SSH_FETCH_LOCK_CLASSID = 0x55AA
from app.persistence.models.job import Job
from app.persistence.models.log_entry import LogEntry
from app.persistence.models.log_source_object import LogSourceObject, SourceObjectStatus
from app.persistence.models.log_ssh_source import LogSshSource
from app.persistence.models.log_ssh_file_checkpoint import LogSshFileCheckpoint
from app.persistence.models.log_ssh_fetch_run import (
    LogSshFetchRun, LogSshFetchRunStatus, LogSshFetchMode, LogSshFetchPhase,
)
from app.persistence.repositories.job_repository import JobRepository
from app.persistence.storage.local import LocalStorage
from app.services.mnp_log_ingestion.LogIngestion import LogIngestion
from app.services.mnp_log_ingestion.io_errors import is_disk_io_error, disk_io_detail
from app.services.mnp_log_ingestion.remote import ssh_client
from app.services.source_ingestion import log_formats

logger = logging.getLogger(__name__)

# Async callback that records live progress for a tracked run (None for the background poller).
ProgressCb = Callable[..., Awaitable[None]]


async def _write_progress(run_id: UUID, *, phase: LogSshFetchPhase | None = None,
                          files_considered: int | None = None, progress: dict | None = None) -> None:
    """Update the run row mid-flight on its OWN short-lived session so GET /fetch-remote/runs/{id}
    reflects progress DURING the fetch. Runs on its own connection, independent of both the per-host
    fetch advisory lock (_host_lock) and Stage 2's per-customer pg_advisory_xact_lock; and
    best-effort: a progress write must never abort the fetch, so failures are logged and swallowed."""
    values: dict = {}
    if phase is not None:
        values["phase"] = phase
    if files_considered is not None:
        values["files_considered"] = files_considered
    if progress is not None:
        values["progress"] = progress
    if not values:
        return
    try:
        async with async_session() as db:
            await db.execute(update(LogSshFetchRun).where(LogSshFetchRun.id == run_id).values(**values))
            await db.commit()
    except Exception:  # never let progress reporting break the actual fetch
        logger.warning("progress write failed for run %s", run_id, exc_info=True)


@asynccontextmanager
async def _host_lock(source: LogSshSource, *, skip_if_busy: bool):
    """Session-scoped advisory lock keyed on host:port, held on a DEDICATED idle connection for the
    whole fetch. Guarantees at most one live SSH connection per server across the poller and manual
    fetches (and across tenants sharing a host), and serialises checkpoint writes. Yields whether the
    lock was acquired.

    - skip_if_busy=True (poller): non-blocking try-lock; yields False if another fetch holds it.
    - skip_if_busy=False (on-demand): blocks up to ssh_fetch_lock_wait_seconds, else raises.

    Closing the connection auto-releases the session-scoped lock, so it can never leak."""
    objid = func.hashtext(f"{source.host.strip().lower()}:{source.port}")
    conn = await engine.connect()
    acquired = False
    try:
        if skip_if_busy:
            acquired = bool(await conn.scalar(
                select(func.pg_try_advisory_lock(SSH_FETCH_LOCK_CLASSID, objid))))
        else:
            try:
                await asyncio.wait_for(
                    conn.execute(select(func.pg_advisory_lock(SSH_FETCH_LOCK_CLASSID, objid))),
                    timeout=settings.ssh_fetch_lock_wait_seconds)
                acquired = True
            except asyncio.TimeoutError as exc:
                raise ssh_client.SshConnectionError(
                    f"another fetch for {source.host}:{source.port} is in progress"
                ) from exc
        yield acquired
    finally:
        if acquired:
            try:
                await conn.scalar(select(func.pg_advisory_unlock(SSH_FETCH_LOCK_CLASSID, objid)))
            except Exception:  # the connection close below releases the lock regardless
                pass
        await conn.close()


#: Rotation renames the active file to the same name plus a number: app.txt -> app.txt.1 -> .2
_ROTATED_COPY_SUFFIX = re.compile(r"\.\d+$")


class SourceNotFetched(RuntimeError):
    """A source is left out of a fetch on purpose; the server itself is not at fault."""


class QueueOnlyLogFormat(SourceNotFetched):
    """A source of a queue-only kind was about to be fetched with the parse queue switched off."""


class LogKindSwitchedOff(SourceNotFetched):
    """A source holds a kind of log that is switched off on this server."""


class WaitingForFiles(SourceNotFetched):
    """The server answered, and the folder or the file of this source is not there yet."""


def _refuse_switched_off_kind(source: LogSshSource) -> None:
    """Refuse to fetch a source whose kind of log is switched off on this server.

    (telemetry source, switch off) -> raises LogKindSwitchedOff ; (WMS source) -> None
    """
    if not log_formats.is_switched_on(source.log_format):
        raise LogKindSwitchedOff(
            f"source {source.name!r} holds {source.log_format!r}, which is switched off on this "
            "server (handheld_telemetry_sources_enabled=False); nothing is fetched from it")


def _is_rotated_copy(remote_path: str) -> bool:
    """Whether a path is a rotated copy, which will not grow again, not the active file.

    >>> _is_rotated_copy("C:/logs/app.txt.1"), _is_rotated_copy("C:/logs/app.txt")
    (True, False)
    """
    return _ROTATED_COPY_SUFFIX.search(_basename(remote_path)) is not None


def _refuse_queue_only_inline(source: LogSshSource) -> None:
    """Refuse to fetch a queue-only kind inline, where the WMS parser would read its bytes.

    (telemetry source, queue off) -> raises QueueOnlyLogFormat ; (any source, queue on) -> None
    """
    if settings.log_parse_worker_enabled:
        return
    if log_formats.traits_of(source.log_format).is_queue_only:
        raise QueueOnlyLogFormat(
            f"source {source.name!r} holds {source.log_format!r}, which is read only through the "
            "parse queue, and the queue is switched off (log_parse_worker_enabled=False)")


def _basename(remote_path: str) -> str:
    """POSIX basename — SFTP paths are forward-slash even on Windows OpenSSH."""
    return remote_path.rstrip("/").rsplit("/", 1)[-1] or remote_path


async def _ingest_chunk(source: LogSshSource, remote_path: str, data: bytes) -> int:
    """Ingest one chunk via Stage 1 and return the number of NEW entries inserted (dedup-aware).

    Opens its OWN short session so no DB connection is held across the SFTP reads — the only thing
    held for the whole per-source loop is the single SFTP connection. The filename is namespaced by
    source so provenance survives when two servers share a basename."""
    filename = f"{source.name}/{_basename(remote_path)}"
    async with async_session() as db:
        ingestion = LogIngestion(LocalStorage(settings.upload_dir), JobRepository(db))
        job = await ingestion.ingest(data, filename, source.customer_code, background=False)
        return await db.scalar(select(Job.chunk_count).where(Job.id == job.id)) or 0


async def _queue_and_checkpoint(source: LogSshSource, remote_path: str, *, size: int, mtime: float,
                                offset: int, head_fp: str | None, storage_key: str,
                                start_offset: int, end_offset: int,
                                content_check: str | None = None) -> None:
    """Record "these bytes still need parsing" AND advance the file checkpoint, atomically.

    This single transaction is the load-bearing guarantee of the whole decoupling. The checkpoint is
    a promise that everything behind it is handled; the queue row is what makes that promise true
    once parsing is no longer inline.

    - Checkpoint advanced WITHOUT the row -> those bytes are skipped forever and nothing reports it.
    - Row written WITHOUT the checkpoint   -> the next poll re-downloads the same bytes.

    Committing both together removes the window entirely, so a crash anywhere before COMMIT simply
    leaves the previous state and the next poll re-fetches (which is exactly today's behaviour).
    """
    now = datetime.now(timezone.utc)
    async with async_session() as db:
        db.add(LogSourceObject(
            customer_code=source.customer_code,
            source_id=source.id,
            source_name=source.name,
            remote_path=remote_path,
            log_format=source.log_format,
            start_offset=start_offset,
            end_offset=end_offset,
            observed_size=size,
            observed_mtime=mtime,
            head_fingerprint=head_fp,
            storage_key=storage_key,
            status=SourceObjectStatus.pending,
            max_attempts=settings.log_parse_max_attempts,
        ))
        stmt = pg_insert(LogSshFileCheckpoint).values(
            source_id=source.id, customer_code=source.customer_code, remote_path=remote_path,
            last_size=size, last_mtime=mtime, last_offset=offset, last_fetched_at=now,
            head_fingerprint=head_fp, consumed_checksum=content_check,
        ).on_conflict_do_update(
            index_elements=["source_id", "remote_path"],
            set_=dict(last_size=size, last_mtime=mtime, last_offset=offset, last_fetched_at=now,
                      head_fingerprint=head_fp, consumed_checksum=content_check),
        )
        await db.execute(stmt)
        await db.commit()          # both, or neither


async def _queue_backlog_exceeded(customer_code: str) -> bool:
    """Backpressure. Today the inline await makes it impossible for the fetcher to outrun the
    database; once decoupled it can, and ./uploads would grow without limit. A tenant already
    holding more than the cap is skipped for this tick."""
    from app.services.workers.log_parse_worker import pending_count  # local: avoids an import cycle
    depth = await pending_count(customer_code)
    if depth > settings.log_parse_queue_max_pending:
        logger.warning(
            "Ingest queue backlog for %s is %d (> %d) — pausing fetch this tick so the parser can "
            "catch up", customer_code, depth, settings.log_parse_queue_max_pending)
        return True
    return False


def _cut_whole_records(data: bytes, *, at_eof: bool, is_inside_oversized_record: bool,
                       holds_unterminated_tail: bool) -> tuple[int, int, bool]:
    r"""Where one read window is cut for a kind whose records must stay whole (pure, no I/O).

    Returns (bytes to drop from the front, bytes to keep after that, still inside an oversized
    record). A record longer than a whole window cannot be staged without cutting it, so it is
    dropped up to and including its newline; everything else is kept up to the last newline, or
    to the end of a file that will not grow again.

    >>> _cut_whole_records(b"a\nb\nhal", at_eof=False, is_inside_oversized_record=False,
    ...                    holds_unterminated_tail=True)
    (0, 4, False)
    >>> _cut_whole_records(b"no newline here", at_eof=False, is_inside_oversized_record=False,
    ...                    holds_unterminated_tail=True)
    (15, 0, True)
    >>> _cut_whole_records(b"its end\nnext\n", at_eof=False, is_inside_oversized_record=True,
    ...                    holds_unterminated_tail=True)
    (8, 0, False)
    >>> _cut_whole_records(b"a\nhalf", at_eof=True, is_inside_oversized_record=False,
    ...                    holds_unterminated_tail=True)
    (0, 2, False)
    >>> _cut_whole_records(b"a\nlast", at_eof=True, is_inside_oversized_record=False,
    ...                    holds_unterminated_tail=False)
    (0, 6, False)
    """
    if is_inside_oversized_record:
        first_newline = data.find(b"\n")
        if first_newline == -1:
            return len(data), 0, True
        return first_newline + 1, 0, False
    if at_eof and not holds_unterminated_tail:
        return 0, len(data), False
    last_newline = data.rfind(b"\n")
    if last_newline == -1 and not at_eof:
        return len(data), 0, True
    return 0, last_newline + 1, False


#: How far back one read goes when looking for the last line end of a file being seeded.
_SEED_SCAN_BLOCK_BYTES = 64 * 1024


async def _last_line_end(client, remote_path: str, size: int, head_fp: str | None) -> int:
    r"""The offset just after the file's last newline, reading backwards from its end.

    (file "a\nb\nhal") -> 4 ; (file "half") -> 0 ; (file "a\nb\n") -> 4
    """
    f = await _open_verified(client, remote_path, size, head_fp)
    try:
        end = size
        while end > 0:
            begin = max(0, end - _SEED_SCAN_BLOCK_BYTES)
            block = await ssh_client.op(f.read(size=end - begin, offset=begin), "read-seed-tail")
            last_newline = block.rfind(b"\n")
            if last_newline != -1:
                return begin + last_newline + 1
            end = begin
        return 0
    finally:
        await f.close()


async def _seed_offset(client, remote_path: str, size: int, head_fp: str | None, *,
                       holds_unterminated_tail: bool) -> int:
    r"""Where "start from now" puts the checkpoint of a file; raises _FileChanged if it was swapped.

    (WMS file of 16 bytes) -> 16 ; (active telemetry file "a\nb\nhal") -> 4
    The end of the file for every kind that takes a file to its end. For the active file of a
    kind whose records must stay whole it is the last line end, otherwise the line being written
    at this moment would be marked as read and its second half would arrive alone.
    """
    if not holds_unterminated_tail:
        return size
    return await _last_line_end(client, remote_path, size, head_fp)


def _content_check_at(state: tuple | None, offset: int) -> str | None:
    """The stored content check of a path, if it describes exactly the bytes before `offset`.

    ((20, 20, "fp", "check"), 20) -> "check" ; (same state, 0) -> None ; (None, 0) -> None
    """
    if state is None or state[1] != offset:
        return None
    return state[3]


async def _seed_checkpoint(client, source: LogSshSource, remote_path: str, size: int,
                           mtime: float, head_fp: str | None, *,
                           checkpoints_complete_lines: bool,
                           holds_unterminated_tail: bool) -> None:
    """Mark a file as read up to now without ingesting it ("start from now").

    (WMS file of 16 bytes) -> checkpoint at 16 ; (active telemetry "a\nb\nhal") -> at 4, checked
    For a kind whose records must stay whole the bytes skipped are read once, without being
    stored or parsed, to keep their content check. Every later skip of those bytes (an append,
    a rename by rotation) has to be proven against it; without it the file would be read from
    its start at the next change, and "start from now" would hold only until then.
    """
    # Step 1: Find where "now" is, because for the active file of such a kind it is the last
    # line end and not the end of the file.
    try:
        seed_at = await _seed_offset(client, remote_path, size, head_fp,
                                     holds_unterminated_tail=holds_unterminated_tail)
        # Step 2: Read the skipped bytes once for their content check where a rename needs it;
        # elsewhere store none, so a check of other bytes can never be taken for this position.
        content_check = None
        if seed_at is not None and checkpoints_complete_lines:
            f = await _open_verified(client, remote_path, size, head_fp)
            try:
                content_check = await _content_check_between(f, 0, seed_at, _EMPTY_CONTENT_CHECK)
            finally:
                await f.close()
    except _FileChanged:
        seed_at = None
    if seed_at is None:
        logger.warning("%s changed while being seeded (rotation in progress); the next poll "
                       "seeds it", _basename(remote_path))
        return
    await _save_ckpt(source, remote_path, size, mtime, seed_at, head_fp,
                     content_check=content_check)


async def _prefix_hash(client, remote_path: str, length: int) -> str | None:
    """The head hash of a file's first `length` bytes, or None when the path is gone."""
    try:
        f = await ssh_client.op(client.open(remote_path, "rb"), f"open-prefix {remote_path}")
    except asyncssh.SFTPNoSuchFile:
        return None
    try:
        return _head_hash(await ssh_client.op(f.read(size=length, offset=0), "read-prefix"))
    finally:
        await f.close()


async def _is_replaced_small_file(client, remote_path: str, ck: tuple | None, size: int,
                                  head_fp: str | None) -> bool:
    """Whether a file too small for a reliable fingerprint is another file than the one read.

    (read 20 bytes "ab..", now 20 other bytes) -> True ; (read 20, now the same 20 + 10) -> False
    `_plan_incremental` trusts the head fingerprint only when both the checkpointed and the
    current size reach ssh_fingerprint_bytes. Below that it falls back to size and time, which
    skips a replacement of equal size and reads a larger one from the old offset. The stored
    fingerprint of a small file is the hash of ALL the bytes it had, so hashing the same number
    of bytes of the current file answers the question exactly. Unknown identity counts as
    replaced: reading a small file again is cheap, skipping its bytes is not recoverable.
    """
    if ck is None:
        return False
    last_size, _last_mtime, _last_offset, stored_fp = ck
    if last_size >= settings.ssh_fingerprint_bytes or size < last_size:
        return False  # the fingerprint is reliable, or the shrink rule already re-reads it
    if stored_fp is None:
        return True
    if size == last_size:
        return head_fp != stored_fp
    return await _prefix_hash(client, remote_path, last_size) != stored_fp


#: The content check of no bytes: crc32 of nothing is 0, adler32 of nothing is 1.
_EMPTY_CONTENT_CHECK = "0000000000000001"
#: How much of a file one read takes when only its content check is wanted.
_CONTENT_CHECK_BLOCK_BYTES = 1024 * 1024


def _extend_content_check(check: str, data: bytes) -> str:
    r"""The content check of some bytes followed by `data`, from the check of those bytes alone.

    >>> whole = _extend_content_check(_EMPTY_CONTENT_CHECK, b"first line\nsecond line\n")
    >>> _extend_content_check(_extend_content_check(_EMPTY_CONTENT_CHECK, b"first line\n"),
    ...                       b"second line\n") == whole
    True

    crc32 and adler32, as 16 hex digits. Chosen because both can be continued from their own
    result: a file is read a tail at a time over many polls, and a cryptographic hash cannot be
    resumed from a stored digest. It guards against two different logs being taken for one, not
    against someone forging a file.
    """
    crc = zlib.crc32(data, int(check[:8], 16))
    adler = zlib.adler32(data, int(check[8:], 16))
    return f"{crc:08x}{adler:08x}"


def _fold(check: str | None, data: bytes) -> str | None:
    """`_extend_content_check`, staying unknown when the check of the bytes before is unknown."""
    return None if check is None else _extend_content_check(check, data)


async def _content_check_between(f, start: int, end: int, check: str) -> str:
    """The content check of an open file through `end`, given its check through `start`."""
    offset = start
    while offset < end:
        block = await ssh_client.op(
            f.read(size=min(_CONTENT_CHECK_BLOCK_BYTES, end - offset), offset=offset),
            "read-content-check")
        if not block:
            break
        check = _extend_content_check(check, block)
        offset += len(block)
    return check


async def _load_resume_states(source: LogSshSource) -> dict[str, tuple]:
    """This source's checkpoints as {path: (size then, bytes read, head hash, content check)}.

    Read apart from `_load_ckpts`, whose four-value shape the planner and the WMS path rely on.
    """
    async with async_session() as db:
        rows = (await db.execute(select(LogSshFileCheckpoint).where(
            LogSshFileCheckpoint.source_id == source.id))).scalars().all()
        return {r.remote_path: (r.last_size, r.last_offset, r.head_fingerprint, r.consumed_checksum)
                for r in rows}


def _resume_candidates(states: dict[str, tuple]) -> tuple[tuple[int, int, str, str], ...]:
    """Every checkpointed file state a file found under another name could have grown from.

    ({"a": (20, 20, "fp", "check"), "b": (9, 0, "fp", "c"), "c": (9, 9, "fp", None)})
        -> ((20, 20, "fp", "check"),)
    As (size then, bytes read, head fingerprint, content check), by bytes read. Left out: a state
    with nothing read (nothing to resume from), and a state without a fingerprint or without a
    content check, because what was read under it cannot be verified.
    """
    usable = {(last_size, last_offset, head_fp, check)
              for (last_size, last_offset, head_fp, check) in states.values()
              if head_fp is not None and check is not None and last_offset > 0}
    return tuple(sorted(usable, key=lambda state: (state[1], state[0], state[2], state[3])))


async def _verified_resume(f, size: int,
                           candidates: tuple[tuple[int, int, str, str], ...]) -> tuple[int, str]:
    """How far into this open file a checkpoint already read, with the check there; (0, empty)
    when no checkpoint is proven to describe it.

    (file "A B", candidate: file "A" read whole) -> (len("A"), check of "A") ; (no proof) -> (0, ..)

    Rotation renames a file and a checkpoint belongs to a path, so a renamed file that also grew
    has no checkpoint of its own and would be read from byte zero: after "start from now" that
    imports the history the seed was there to skip. A candidate is accepted only when all of
    this holds, read from the same handle the range is then read from:
    - the file is at least as long as the candidate was;
    - it begins with the bytes the candidate's head fingerprint was taken over;
    - the content check of EVERY byte up to the candidate's offset equals the stored one.
    The head alone is not enough: two logs can share their first lines and differ afterwards,
    and skipping to a trusted offset would lose what lies between. The check costs one read of
    the bytes that would otherwise be read AND parsed again. Candidates are tried from the
    shortest read to the longest, so the file is read once; the furthest proven one wins.
    """
    hash_of_first: dict[int, str] = {}
    checked_to, check = 0, _EMPTY_CONTENT_CHECK
    resume_at, resume_check = 0, _EMPTY_CONTENT_CHECK
    for last_size, last_offset, head_fp, stored_check in candidates:
        if last_size > size or last_offset > size:
            continue  # this file is shorter than that one was: it cannot be its continuation
        length = min(settings.ssh_fingerprint_bytes, last_size)
        if length not in hash_of_first:
            head = await ssh_client.op(f.read(size=length, offset=0), "read-resume-head")
            hash_of_first[length] = _head_hash(head)
        if hash_of_first[length] != head_fp:
            continue
        check = await _content_check_between(f, checked_to, last_offset, check)
        checked_to = last_offset
        if check == stored_check:
            resume_at, resume_check = last_offset, check
    return resume_at, resume_check


async def _proven_start(f, size: int, start: int, check_at_start: str | None,
                        candidates: tuple[tuple[int, int, str, str], ...]) -> tuple[int, str]:
    """Where reading this open file may begin, with the content check there: the planned
    offset if the bytes before it are proven, else the furthest proven one, else the start.

    (planned 30, bytes 0..30 match the stored check) -> (30, check)
    (planned 30, they differ or no check is stored)   -> a proven resume point, or (0, empty)

    The planner decides from head fingerprint, size and modified time. That is enough to say a
    file is NOT the one read before, but not that it IS: another file can share all three, or
    share the head and be larger. So every byte the plan wants to skip is read here and checked
    against the checkpoint before it is skipped. This costs one read of the already-read part of
    a file each time it has new bytes, and nothing is parsed twice. Without proof the file is
    read from its start, and the event key drops what is already stored.
    """
    if start > 0 and check_at_start is not None:
        if await _content_check_between(f, 0, start, _EMPTY_CONTENT_CHECK) == check_at_start:
            return start, check_at_start
    return await _verified_resume(f, size, candidates)


async def _stage_range(client, remote_path: str, start: int, size: int, *,
                       source: LogSshSource, mtime: float, head_fp: str | None,
                       keeps_records_whole: bool = False,
                       holds_unterminated_tail: bool = False,
                       resume_candidates: tuple[tuple[int, int, str, str], ...] = (),
                       content_check_at_start: str | None = None) -> tuple[int, int, int]:
    """Queue-mode counterpart of _pull_range: download the newline-aligned windows and SAVE them,
    but do NOT parse. Returns (new_offset, bytes_read, objects_queued).

    `mtime` and `head_fp` are threaded through rather than defaulted, because they are written onto
    the checkpoint and are what `_plan_incremental` uses to detect rotation. Writing a placeholder
    here would make every next poll think the file had been replaced and re-read it whole.

    Each window is checkpointed with its own queue row, so a long catch-up becomes several
    independently retryable units and partial progress survives a crash mid-file.

    The handle comes from `_open_verified`, so the bytes saved here are the bytes `head_fp` names.

    `keeps_records_whole` (chunk 363) is set for a kind whose records must not be cut, and
    `holds_unterminated_tail` for the ACTIVE file of such a kind. The window is then cut by
    `_cut_whole_records`: the last window also stops at its last newline, and the checkpoint with
    it, so a line the server is still writing is read whole by a later poll; and a record longer
    than a whole window is dropped and reported instead of being staged as fragments. With both
    off, which is every WMS file, each window is cut exactly as before.

    For such a kind the checkpoint also carries a content check of every byte it has passed,
    and no byte is skipped unproven (`_proven_start`): reading begins at `start` only when the
    bytes before it match `content_check_at_start`; otherwise where one of `resume_candidates`
    (the checkpointed file states, for a file found under a new name) is proven to end; otherwise
    at the start of the file. None of this is reached by a WMS file.
    """
    storage = LocalStorage(settings.upload_dir)
    offset, bytes_read, queued = start, 0, 0
    check: str | None = None
    checkpointed_offset, is_inside_oversized_record = start, False
    f = await _open_verified(client, remote_path, size, head_fp)
    try:
        if keeps_records_whole:
            offset, check = await _proven_start(f, size, start, content_check_at_start,
                                                resume_candidates)
            if offset != start:
                logger.info("fetch.start_moved source=%s file=%s planned=%d proven=%d size=%d",
                            source.name, _basename(remote_path), start, offset, size)
        oversized_record_start, check_at_oversized_record_start = offset, check
        while offset < size:
            window = min(settings.ssh_max_file_size, size - offset)
            data = await ssh_client.op(f.read(size=window, offset=offset), "read")
            if not data:
                break
            at_eof = offset + len(data) >= size
            if keeps_records_whole:
                was_inside = is_inside_oversized_record
                dropped, kept, is_inside_oversized_record = _cut_whole_records(
                    data, at_eof=at_eof, is_inside_oversized_record=was_inside,
                    holds_unterminated_tail=holds_unterminated_tail)
                if is_inside_oversized_record and not was_inside:
                    oversized_record_start, check_at_oversized_record_start = offset, check
                    logger.critical(
                        "fetch.record_oversized source=%s file=%s offset=%d window_bytes=%d - a "
                        "record is longer than the read window; it is dropped whole, because "
                        "staging it would cut it into fragments", source.name,
                        _basename(remote_path), offset, window)
                if dropped:
                    check = _fold(check, data[:dropped])  # dropped bytes are still file bytes
                    offset += dropped
                    continue
                if not kept:
                    break  # only an unfinished line is new: queue nothing, move no checkpoint
                data = data[:kept]
                check = _fold(check, data)
            elif not at_eof:
                nl = data.rfind(b"\n")
                data = data[: nl + 1] if nl != -1 else data
            chunk_start, chunk_end = offset, offset + len(data)
            key = f"{source.customer_code}/{uuid4().hex}/{source.name}-{_basename(remote_path)}"
            await storage.save(key, data)
            await _queue_and_checkpoint(
                source, remote_path, size=size, mtime=mtime, offset=chunk_end, head_fp=head_fp,
                storage_key=key, start_offset=chunk_start, end_offset=chunk_end,
                content_check=check)
            queued += 1
            offset = chunk_end
            checkpointed_offset = chunk_end
            bytes_read += len(data)
    finally:
        await f.close()
    if is_inside_oversized_record and holds_unterminated_tail:
        # The poll ended inside an oversized record the server is still writing. Stay at its
        # start, so the next poll sees it whole and drops it whole; moving past the part read so
        # far would make its remaining tail arrive alone and be staged as a broken line.
        offset, check = oversized_record_start, check_at_oversized_record_start
    if offset != checkpointed_offset:
        # The position moved without a queued range: an oversized record was dropped, or reading
        # resumed where a renamed file's checkpoint ended. Record it, otherwise every poll would
        # do the same work again.
        await _save_ckpt(source, remote_path, size, mtime, offset, head_fp, content_check=check)
    return offset, bytes_read, queued


async def _pull_range(client, remote_path: str, start: int, size: int, *,
                      source: LogSshSource, head_fp: str | None = None) -> tuple[int, int, int]:
    """Read [start, size) of a remote file in newline-aligned windows (≤ ssh_max_file_size each),
    ingesting each. Never ingests a partial trailing line: a window that doesn't reach EOF is trimmed
    to its last newline. Every SFTP call is bounded by ssh_client.op; no DB session is held across a
    read. The handle comes from `_open_verified`, so with a `head_fp` the bytes ingested are the bytes
    that fingerprint names. Returns (new_offset, bytes_read, entries_inserted)."""
    offset, bytes_read, inserted = start, 0, 0
    f = await _open_verified(client, remote_path, size, head_fp)
    try:
        while offset < size:
            window = min(settings.ssh_max_file_size, size - offset)
            data = await ssh_client.op(f.read(size=window, offset=offset), "read")
            if not data:
                break
            at_eof = offset + len(data) >= size
            if not at_eof:
                nl = data.rfind(b"\n")
                # a full window with no newline = one absurdly long line; ingest it whole to progress.
                data = data[: nl + 1] if nl != -1 else data
            inserted += await _ingest_chunk(source, remote_path, data)
            offset += len(data)
            bytes_read += len(data)
    finally:
        await f.close()
    return offset, bytes_read, inserted


async def _matches_or_wait(client, source: LogSshSource, pattern: str) -> list:
    """The paths the pattern matches; for a kind that waits, "nothing yet" raises WaitingForFiles.

    (WMS source, nothing matches) -> a failure as always, saying what is missing ; (telemetry
    source, folder missing or empty) -> raises WaitingForFiles ; (telemetry source, folder not
    readable) -> the permission error, a failure.
    """
    waits = log_formats.traits_of(source.log_format).waits_for_its_files
    try:
        matches = await ssh_client.op(client.glob(pattern), "glob")
        if matches or not waits:
            return matches
    except ssh_client.NOTHING_MATCHED:
        pass
    # The library gives one answer for a missing folder, an empty one and a denied one, so the
    # server is asked again; only true absence comes back as a reason, a fault raises.
    reason = await ssh_client.reason_nothing_is_there_yet(client, source)
    if waits:
        raise WaitingForFiles(reason)
    # A kind that does not wait fails as it always did; only the words changed, from the
    # library's "No matches found" to which of the two it is.
    raise ssh_client.SshConnectionError(f"Nothing to fetch: {ssh_client.as_a_fault(reason)}")


async def _list(client, source: LogSshSource) -> list[tuple[str, int, float]]:
    """(path, size, mtime) for every file matching the source's dir/glob. Glob and per-file stat are
    each bounded by ssh_client.op; a file that vanishes between glob and stat is skipped, but an op
    TIMEOUT propagates (it means a hung connection, not a missing file)."""
    pattern = f"{source.remote_log_dir.rstrip('/')}/{source.file_glob}"
    out: list[tuple[str, int, float]] = []
    for m in await _matches_or_wait(client, source, pattern):
        path = str(m)
        try:
            attrs = await ssh_client.op(client.stat(path), "stat")
        except ssh_client.NOTHING_MATCHED:
            continue  # vanished between glob and stat
        except (OSError, asyncssh.Error):
            # Listed, and then refused: for a kind that says so this is a fault to report,
            # otherwise a source that may read none of its files would report healthy polls.
            if log_formats.traits_of(source.log_format).fails_on_unreadable_file:
                raise
            continue  # the WMS log passes it over, as it always did
        if attrs.size is None:  # directories etc.
            continue
        out.append((path, int(attrs.size), float(attrs.mtime or 0.0)))
    return sorted(out)


async def _load_ckpts(source: LogSshSource) -> dict[str, tuple[int, float, int, str | None]]:
    """Snapshot this source's checkpoints once (own short session) as
    {remote_path: (last_size, last_mtime, last_offset, head_fingerprint)}, so the per-file decision
    loop holds no DB connection during the SFTP transfer."""
    async with async_session() as db:
        rows = (await db.execute(select(LogSshFileCheckpoint).where(
            LogSshFileCheckpoint.source_id == source.id))).scalars().all()
        return {r.remote_path: (r.last_size, r.last_mtime, r.last_offset, r.head_fingerprint)
                for r in rows}


#: "Leave the stored content check as it is": the default of `_save_ckpt`, so the callers that
#: only refresh size, time or fingerprint of an unchanged position do not wipe it.
_KEEP_CONTENT_CHECK = object()


async def _save_ckpt(source: LogSshSource, remote_path: str, size: int, mtime: float, offset: int,
                     head_fingerprint: str | None = None, *,
                     content_check: object = _KEEP_CONTENT_CHECK) -> None:
    """Upsert the file checkpoint on its OWN short session. ON CONFLICT DO UPDATE so an overlapping
    write (should the per-host lock ever be bypassed) can never raise a unique-constraint error.

    `content_check` (chunk 363) is written only when given; a kept check stays valid exactly as
    long as the offset does not move, which is what the callers that keep it guarantee."""
    now = datetime.now(timezone.utc)
    changed = dict(last_size=size, last_mtime=mtime, last_offset=offset, last_fetched_at=now,
                   head_fingerprint=head_fingerprint)
    if content_check is not _KEEP_CONTENT_CHECK:
        changed["consumed_checksum"] = content_check
    async with async_session() as db:
        stmt = pg_insert(LogSshFileCheckpoint).values(
            source_id=source.id, customer_code=source.customer_code, remote_path=remote_path,
            **changed,
        ).on_conflict_do_update(
            index_elements=["source_id", "remote_path"], set_=changed,
        )
        await db.execute(stmt)
        await db.commit()


def _head_hash(data: bytes | None) -> str:
    """sha256 of a file's first ssh_fingerprint_bytes - the content signature behind rotation detection."""
    return hashlib.sha256(data or b"").hexdigest()


@dataclass(frozen=True)
class _Probe:
    """A file's identity sampled at ONE instant: size, mtime and head hash of the same bytes."""
    size: int
    mtime: float
    head_fp: str


async def _probe(client, remote_path: str) -> _Probe | None:
    """Open the file once and take size, mtime AND the head hash from that single handle. None when
    the path no longer exists.

    Why one handle, rather than the listing's stat plus a later read: `_list` stats every file at
    poll start and the loop reaches a given file seconds to tens of seconds later. The remote rotates
    by rename cascade, so a rotation in between pairs the OLD file's (size, mtime) with the NEW
    file's head. That torn triple never matches the content-identity index, reads as "rotated", and
    re-downloads the whole chain - then gets written to the checkpoint and poisons the next poll too
    (chunk 116: TMP-AZ-BEC01, 2026-09-17). An SFTP handle stays bound to the file it opened even if
    the path is renamed underneath it, so fstat + read on that handle describe one file.

    None, not an exception, for a vanished path: mid-cascade a name is briefly absent, and that must
    cost this file one poll, not the whole source. Each op is timeout-bounded as before.
    """
    try:
        f = await ssh_client.op(client.open(remote_path, "rb"), f"open-head {remote_path}")
    except asyncssh.SFTPNoSuchFile:
        return None
    try:
        attrs = await ssh_client.op(f.stat(), "fstat-head")
        data = await ssh_client.op(
            f.read(size=settings.ssh_fingerprint_bytes, offset=0), "read-head")
    finally:
        await f.close()
    return _Probe(int(attrs.size or 0), float(attrs.mtime or 0.0), _head_hash(data))


class _FileChanged(Exception):
    """The file at a path is not the one `_probe` described (swapped or gone before the download)."""


async def _open_verified(client, remote_path: str, size: int, head_fp: str | None):
    """Open for download and confirm it is still the file `_probe` described, by re-hashing the head
    on the download handle. This closes the probe-to-download gap: a file swapped in that window
    would otherwise be ingested and checkpointed under the wrong identity. Files shorter than
    ssh_fingerprint_bytes have no reliable head identity (same rule as `_plan_incremental`) and open
    unverified, exactly as before. Raises _FileChanged so the caller skips just this file."""
    try:
        f = await ssh_client.op(client.open(remote_path, "rb"), f"open {remote_path}")
    except asyncssh.SFTPNoSuchFile as exc:
        raise _FileChanged(remote_path) from exc
    n = settings.ssh_fingerprint_bytes
    if head_fp is not None and size >= n:
        try:
            head = await ssh_client.op(f.read(size=n, offset=0), "read-head-verify")
        except BaseException:
            await f.close()
            raise
        if _head_hash(head) != head_fp:
            await f.close()
            raise _FileChanged(remote_path)
    return f


async def _prune_checkpoints(source: LogSshSource, present_paths: set[str]) -> None:
    """Best-effort delete of checkpoints for paths no longer in the listing AND older than the
    retention window. Skips entirely on an empty listing so a transient empty glob never wipes
    everything. Never raises — housekeeping must not fail a fetch."""
    if not present_paths:
        return
    cutoff = datetime.now(timezone.utc) - timedelta(days=settings.ssh_checkpoint_retention_days)
    try:
        async with async_session() as db:
            await db.execute(delete(LogSshFileCheckpoint).where(
                LogSshFileCheckpoint.source_id == source.id,
                LogSshFileCheckpoint.remote_path.notin_(present_paths),
                LogSshFileCheckpoint.last_fetched_at < cutoff,
            ))
            await db.commit()
    except Exception:
        logger.warning("checkpoint prune failed for source %s", source.id, exc_info=True)


@dataclass
class _FetchPlan:
    """Per-file decision for incremental mode: whether to transfer, from what offset, and (when
    skipping) the offset to record on the path's checkpoint."""
    do_pull: bool
    start: int = 0
    save_offset: int | None = None   # skip case: upsert the path checkpoint at this consumed offset
    reason: str = ""


def _plan_incremental(ck: tuple | None, sig_consumed: dict[tuple[str, int, float], int],
                      size: int, mtime: float, head_fp: str | None, n: int) -> _FetchPlan:
    """PURE per-file decision for incremental mode (no I/O), so it is exhaustively unit-testable.

    - `ck` = (last_size, last_mtime, last_offset, head_fingerprint) for THIS path, or None.
    - `sig_consumed` = {(head_fp, size, mtime): max_offset}, a content-identity index built once from
      THIS source's pre-poll checkpoint snapshot. It lets us recognise a file whose bytes we have
      ALREADY fully ingested under a DIFFERENT path — which is exactly what rename-cascade rotation
      produces (app.txt -> app.txt.1 -> app.txt.2 ...) — and skip re-transferring it.

    Order matters: the content-identity skip (2) is checked before the same-path rotation re-read (3),
    because a cascaded file looks 'rotated' at its new path yet its bytes are already in the DB.
    """
    stored_fp = ck[3] if ck else None
    fp_reliable = ck is not None and stored_fp is not None and ck[0] >= n and size >= n
    rotated = fp_reliable and stored_fp != head_fp

    # 1. genuinely unchanged at this path -> skip (backfill a legacy NULL fingerprint if needed).
    if ck and not rotated and size == ck[0] and mtime == ck[1]:
        return _FetchPlan(False, save_offset=(ck[2] if stored_fp is None else None), reason="unchanged")

    # 2. content we've ALREADY fully ingested, now appearing at a new path (rotation cascade).
    #    Match the FULL (fingerprint, size, mtime) triple — a rename preserves all three — so a false
    #    skip is effectively impossible; any mismatch falls through to a safe (re)read, and the
    #    entry_hash dedup remains the correctness backstop for whatever we DO transfer. Requires
    #    size >= n so the head fingerprint is a reliable content identity (same rule as fp_reliable).
    if head_fp is not None and size >= n and sig_consumed.get((head_fp, size, mtime), -1) >= size:
        return _FetchPlan(False, save_offset=size, reason="rotated-content-skip")

    # 3. rotation/replace/truncation ON THIS path -> re-read whole (dedup drops any overlap).
    if rotated or (ck and size < ck[0]):
        return _FetchPlan(True, start=0, reason="rotated-reread")

    # 4. tail from the last offset (or from 0 for a brand-new path).
    start = ck[2] if ck else 0
    if ck and start >= size:  # metadata changed but no new bytes
        return _FetchPlan(False, save_offset=start, reason="no-new-bytes")
    return _FetchPlan(True, start=start, reason=("append" if ck else "new-file"))


async def _fetch_source(source: LogSshSource, mode: LogSshFetchMode,
                        from_ts: datetime | None, *,
                        on_listed: ProgressCb | None = None,
                        on_file: ProgressCb | None = None) -> dict:
    """Fetch one server. Pins the host fingerprint on first connect; per-file incremental tail or
    whole-file (timestamp/full) reads. Returns this source's stats.

    Holds NO long-lived DB session — the only thing held for the whole loop is the single SFTP
    connection; every DB touch (checkpoint preload, pin, per-file save) uses its own short session.
    The caller wraps this in _host_lock so at most one connection exists per server.

    Progress hooks (no-ops for the poller): `on_listed(considered)` fires once the remote dir is
    globbed; `on_file(files_done, files_total, current_file, bytes_so_far, entries_so_far)` fires
    after EVERY listed file — including unchanged/skipped ones — so a progress bar advances smoothly."""
    considered = fetched = entries = total_bytes = content_skipped = io_skipped = queued = 0
    vanished = changed = 0
    per_file: list[dict] = []
    # Queue mode: download + save + record a work row, and let the parse worker do Stage 1. With the
    # flag off, every line below behaves exactly as it did before this feature existed.
    queue_mode = bool(settings.log_parse_worker_enabled)
    _refuse_switched_off_kind(source)  # before any connection, download or checkpoint
    _refuse_queue_only_inline(source)
    checkpoints_complete_lines = log_formats.traits_of(source.log_format).checkpoints_complete_lines
    ckpts = await _load_ckpts(source)  # {path: (last_size, last_mtime, last_offset, head_fingerprint)}
    # Only a kind whose records are deduplicated by their own key may resume across a rename, and
    # only an incremental read: "full" means every byte again, whatever was read before.
    resume_states = await _load_resume_states(source) if checkpoints_complete_lines else {}
    resume_candidates = (_resume_candidates(resume_states)
                         if mode == LogSshFetchMode.incremental else ())
    # Content-identity index from the SAME pre-poll snapshot: (head_fp, size, mtime) -> max consumed
    # offset. Built once and immutable during the loop, so a file processed later still sees a content
    # signature even after we've upserted the checkpoint of the path that used to hold it this poll.
    # This is what lets rename-cascade rotation skip re-downloading content already in the DB.
    sig_consumed: dict[tuple[str, int, float], int] = {}
    for (l_size, l_mtime, l_off, l_fp) in ckpts.values():
        if l_fp is not None:
            key = (l_fp, l_size, l_mtime)
            sig_consumed[key] = max(sig_consumed.get(key, -1), l_off)
    async with ssh_client.sftp(source) as (client, fp):
        if not source.host_key_fingerprint:  # pin on first successful connect
            async with async_session() as db:
                await db.execute(update(LogSshSource).where(LogSshSource.id == source.id)
                                 .values(host_key_fingerprint=fp))
                await db.commit()
            source.host_key_fingerprint = fp  # keep the in-memory copy consistent

        listing = await _list(client, source)
        considered = len(listing)
        if on_listed:
            await on_listed(considered)
        # timestamp mode: narrow to the files whose mtime could hold entries at/after from_ts.
        selected = (_select_timestamp_files(listing, from_ts)
                    if (mode == LogSshFetchMode.timestamp and from_ts) else None)
        for idx, (path, _listed_size, _listed_mtime) in enumerate(listing):
            start, do_pull = 0, True
            # ONE sample per file: size, mtime and head hash from a single handle (see _probe). The
            # listing's size/mtime were taken at poll start and serve only enumeration and the
            # timestamp-mode selection above; after a rotation they describe a different file, and
            # pairing them with a fresh head hash is exactly the torn checkpoint chunk 116 fixes.
            probe = await _probe(client, path)
            if probe is None:
                vanished += 1
                logger.warning(
                    "%s/%s vanished between listing and read (rotation in progress); skipping it "
                    "this poll", source.name, _basename(path))
                per_file.append({"file": path, "vanished": True})
                if on_file:
                    await on_file(idx + 1, considered, path, total_bytes, entries)
                continue
            size, mtime, head_fp = probe.size, probe.mtime, probe.head_fp
            holds_unterminated_tail = checkpoints_complete_lines and not _is_rotated_copy(path)
            if mode == LogSshFetchMode.seed:
                # "start from now": mark this file as fully consumed up to its current end WITHOUT
                # ingesting anything, so a later poll only picks up new appends (zero backfill).
                do_pull = False
                await _seed_checkpoint(client, source, path, size, mtime, head_fp,
                                       checkpoints_complete_lines=checkpoints_complete_lines,
                                       holds_unterminated_tail=holds_unterminated_tail)
            elif selected is not None and path not in selected:
                # timestamp resume: seed this pre-window file's checkpoint to its current end WITHOUT
                # ingesting, so once auto-polling resumes the incremental poller only appends new
                # bytes and never backfills the pre-window history (forward-only resume, §4.4).
                do_pull = False
                await _seed_checkpoint(client, source, path, size, mtime, head_fp,
                                       checkpoints_complete_lines=checkpoints_complete_lines,
                                       holds_unterminated_tail=holds_unterminated_tail)
            elif mode == LogSshFetchMode.incremental:
                # The head hash (first N bytes) identifies content: it detects a reused path
                # (rotation) even when size + mtime coincidentally match, AND — via sig_consumed —
                # recognises content we already ingested that has cascaded to a new path, so we skip
                # re-downloading it. The first-N-bytes hash is a STABLE identity once size >= N
                # (append-only logs never rewrite their first N bytes); below N we fall back to
                # size/mtime and never mistake a small-file append for a rotation.
                plan = _plan_incremental(ckpts.get(path), sig_consumed, size, mtime, head_fp,
                                         settings.ssh_fingerprint_bytes)
                if checkpoints_complete_lines and await _is_replaced_small_file(
                        client, path, ckpts.get(path), size, head_fp):
                    plan = _FetchPlan(True, start=0, reason="replaced-small-file")
                if checkpoints_complete_lines and plan.reason == "rotated-content-skip":
                    # Head, size and time say "a fully read file under a new name". For this
                    # kind that is a claim to prove, not a reason to skip: open it, and
                    # `_proven_start` reads nothing only if every byte matches.
                    plan = _FetchPlan(True, start=0, reason="rotated-content-verify")
                do_pull, start = plan.do_pull, plan.start
                if not do_pull and plan.save_offset is not None:
                    # A content check describes the bytes up to ONE offset. It is kept where the
                    # offset stays where it was, and cleared where this path takes over another
                    # file's position, because the check stored here belongs to other bytes.
                    stays_put = plan.reason in ("unchanged", "no-new-bytes")
                    await _save_ckpt(
                        source, path, size, mtime, plan.save_offset, head_fp,
                        content_check=_KEEP_CONTENT_CHECK if stays_put else None)
                if plan.reason == "rotated-content-skip":
                    content_skipped += 1
            # timestamp (selected) / full: do_pull stays True, start stays 0 — dedup drops any overlap

            if do_pull:
                try:
                    if queue_mode:
                        # Download + save + queue. _stage_range advances the checkpoint itself, in
                        # the same transaction as each queue row, so no _save_ckpt call follows.
                        new_off, read, ins = await _stage_range(
                            client, path, start, size, source=source, mtime=mtime, head_fp=head_fp,
                            keeps_records_whole=checkpoints_complete_lines,
                            holds_unterminated_tail=holds_unterminated_tail,
                            resume_candidates=resume_candidates,
                            content_check_at_start=_content_check_at(
                                resume_states.get(path), start))
                    else:
                        new_off, read, ins = await _pull_range(
                            client, path, start, size, source=source, head_fp=head_fp)
                except _FileChanged:
                    # Swapped or removed between probe and download (a rotation landing in that
                    # window). Nothing was read or checkpointed; the next poll re-probes it.
                    changed += 1
                    logger.warning(
                        "%s/%s changed between probe and download (rotation in progress); skipping "
                        "it this poll", source.name, _basename(path))
                    per_file.append({"file": path, "changed": True})
                except Exception as exc:
                    # A dead disk sector hit while ingesting THIS file must not abort the whole source
                    # (nor the poll). Skip this file, record it, and move to the next — the checkpoint
                    # is left unadvanced so a later retry can pick it up if the sector ever reads again.
                    if not is_disk_io_error(exc):
                        raise
                    io_skipped += 1
                    logger.critical(
                        "DISK I/O ERROR fetching %s/%s: %s — skipping this file, continuing the poll. "
                        "The disk has an unreadable sector; ensure backups.",
                        source.name, _basename(path), disk_io_detail(exc),
                    )
                    per_file.append({"file": path, "io_error": disk_io_detail(exc)})
                else:
                    if queue_mode:
                        # _stage_range already committed the checkpoint with each queue row; calling
                        # _save_ckpt here would be a second, non-atomic write of the same fact.
                        queued += ins
                        per_file.append({"file": path, "bytes": read, "objects_queued": ins})
                    else:
                        await _save_ckpt(source, path, size, mtime, new_off, head_fp)
                        entries += ins
                        per_file.append({"file": path, "bytes": read, "new_entries": ins})
                    fetched += 1
                    total_bytes += read

            if on_file:
                await on_file(idx + 1, considered, path, total_bytes, entries)

        # housekeeping: drop checkpoints for paths that vanished long ago (best-effort, non-empty only)
        await _prune_checkpoints(source, {p for p, _, _ in listing})

    # `entries_ingested` stays in the shape for compatibility, but in queue mode it is necessarily 0
    # at this point: the bytes are recorded, not yet parsed. `objects_queued` is the honest number
    # for that phase, and the real entry count lands on the log_source_objects row afterwards.
    return {"source": source.name, "files_considered": considered, "files_fetched": fetched,
            "bytes_fetched": total_bytes, "entries_ingested": entries,
            "objects_queued": queued,
            "content_skipped": content_skipped, "io_skipped": io_skipped,
            "vanished": vanished, "changed": changed, "by_file": per_file}


def _select_timestamp_files(listing: list[tuple[str, int, float]], from_ts: datetime) -> set[str]:
    """Files whose mtime could contain entries at/after `from_ts`: every file last modified at/after
    from_ts, PLUS the single newest file modified before it (the active file whose mtime trails its
    contents). Bytes are deduped on ingest, so over-selecting only costs bandwidth."""
    cutoff = from_ts.timestamp()
    chosen = {p for p, _, m in listing if m >= cutoff}
    older = [(m, p) for p, _, m in listing if m < cutoff]
    if older:
        chosen.add(max(older)[1])
    return chosen


async def _load_sources(db: AsyncSession, customer_code: str, source_id: UUID | None,
                        *, enabled_only: bool = False, disabled_only: bool = False) -> list[LogSshSource]:
    """Resolve the sources a fetch targets: one explicit source, or all of the customer's. The poller
    restricts to enabled ones (`enabled_only`); a manual 'fetch all' restricts to disabled ones
    (`disabled_only`, the ownership contract — the poller owns enabled sources)."""
    stmt = select(LogSshSource).where(LogSshSource.customer_code == customer_code)
    if source_id is not None:
        stmt = stmt.where(LogSshSource.id == source_id)
    elif enabled_only:
        stmt = stmt.where(LogSshSource.enabled.is_(True))
    elif disabled_only:
        stmt = stmt.where(LogSshSource.enabled.is_(False))
    return list((await db.execute(stmt.order_by(LogSshSource.name.asc()))).scalars().all())


async def _local_min_ts(db: AsyncSession, customer_code: str) -> datetime | None:
    return await db.scalar(
        select(func.min(LogEntry.timestamp)).where(LogEntry.customer_code == customer_code)
    )


_STARTS_WORTH_KEEPING = (LogSshFetchMode.seed, LogSshFetchMode.timestamp)
#: A start point as the source row stores it: (mode value or None, its time or None).
_Start = tuple[str | None, datetime | None]
_NO_START: _Start = (None, None)


def _start_still_owed(mode: LogSshFetchMode, from_ts: datetime | None, pending: _Start, *,
                      was_applied: bool) -> _Start:
    r"""The start point a source still owes after one fetch, to store on its row.

    A start ("from now", "from this time") is owed until a fetch has applied it to every file
    it listed. A fetch that waited, failed, or lost a file to a rotation has not, so the start
    stays, and the next fetch that can apply it does; otherwise that fetch would read from
    byte zero although no backfill was asked for.

    >>> seed, poll, full = (LogSshFetchMode.seed, LogSshFetchMode.incremental,
    ...                     LogSshFetchMode.full)
    >>> _start_still_owed(seed, None, (None, None), was_applied=False)   # setup failed or waited
    ('seed', None)
    >>> _start_still_owed(seed, None, (None, None), was_applied=True)    # setup marked the files
    (None, None)
    >>> _start_still_owed(poll, None, ("seed", None), was_applied=False) # the poll waited again
    ('seed', None)
    >>> _start_still_owed(poll, None, ("seed", None), was_applied=True)  # the poll applied it
    (None, None)
    >>> _start_still_owed(full, None, ("seed", None), was_applied=False) # everything was asked
    (None, None)
    """
    if mode == LogSshFetchMode.full or was_applied:
        return _NO_START
    if mode in _STARTS_WORTH_KEEPING:
        return (mode.value, from_ts)
    return pending


async def _record_success(source: LogSshSource, *, drive_breaker: bool,
                          start_owed: _Start = _NO_START) -> None:
    """Stamp a successful attempt: last_ok_at + last_attempt_at now, clear last_error. When driven by
    the poller, reset the circuit breaker (consecutive_failures=0, auto_disabled_at=None). Reads the
    row fresh so it is safe to call repeatedly on the same source object."""
    now = datetime.now(timezone.utc)
    async with async_session() as db:
        row = await db.get(LogSshSource, source.id)
        if row is None:
            return
        row.last_ok_at, row.last_error, row.last_attempt_at = now, None, now
        row.waiting_reason = None
        row.pending_start_mode, row.pending_start_from = start_owed
        if drive_breaker:
            row.consecutive_failures, row.auto_disabled_at = 0, None
        await db.commit()
    source.consecutive_failures, source.auto_disabled_at = 0, None  # keep caller's copy in sync


def _start_to_apply(source: LogSshSource, mode: LogSshFetchMode,
                    from_ts: datetime | None) -> tuple[LogSshFetchMode, datetime | None]:
    """The start this fetch runs with: its own, or one that was chosen while nothing was there.

    (incremental fetch, "from now" chosen earlier on a missing folder) -> (seed, None) ;
    (incremental fetch, nothing pending) -> (incremental, None) ; (any explicit start) -> itself.
    """
    if mode != LogSshFetchMode.incremental or not source.pending_start_mode:
        return mode, from_ts
    return LogSshFetchMode(source.pending_start_mode), source.pending_start_from


async def _record_waiting(source: LogSshSource, reason: str, *, drive_breaker: bool,
                          start_owed: _Start = _NO_START) -> None:
    """Stamp a poll that reached the server and found nothing to fetch yet.

    (telemetry row, folder not there) -> attempt stamped, reason stored, no error, failure
    counter back to 0. `last_ok_at` is left alone: nothing was fetched. A "from now" or
    "from this time" start that found nothing to apply to is kept for the first file.
    """
    now = datetime.now(timezone.utc)
    async with async_session() as db:
        row = await db.get(LogSshSource, source.id)
        if row is None:
            return
        row.last_attempt_at, row.last_error, row.waiting_reason = now, None, reason[:2000]
        row.pending_start_mode, row.pending_start_from = start_owed
        # The server answered, so an earlier run of failures is over; otherwise ten polls of
        # waiting after nine failures would switch off a source that has nothing wrong.
        if drive_breaker:
            row.consecutive_failures, row.auto_disabled_at = 0, None
        await db.commit()
    if drive_breaker:
        source.consecutive_failures, source.auto_disabled_at = 0, None


async def _record_failure(source: LogSshSource, exc: Exception, *, drive_breaker: bool,
                          start_owed: _Start = _NO_START) -> bool:
    """Stamp a failed attempt: last_attempt_at + last_error. When driven by the poller, increment
    consecutive_failures and — once it reaches ssh_auto_disable_after_failures (breaker, 0=off) on a
    still-enabled source — flip enabled=False + auto_disabled_at (manual-only, so no retry storm and
    no surprise backfill). Returns True if it auto-disabled. Reads the row fresh so repeated calls
    increment correctly."""
    now = datetime.now(timezone.utc)
    auto_disabled = False
    async with async_session() as db:
        row = await db.get(LogSshSource, source.id)
        if row is None:
            return False
        row.last_attempt_at, row.last_error = now, str(exc)[:2000]
        row.waiting_reason = None
        row.pending_start_mode, row.pending_start_from = start_owed
        if drive_breaker:
            row.consecutive_failures = (row.consecutive_failures or 0) + 1
            thr = settings.ssh_auto_disable_after_failures
            if thr > 0 and row.consecutive_failures >= thr and row.enabled:
                row.enabled, row.auto_disabled_at = False, now
                row.last_error = (f"Auto-disabled after {row.consecutive_failures} consecutive "
                                  f"failures — re-enable and run a bounded resume. "
                                  f"Last error: {str(exc)[:1500]}")
                auto_disabled = True
        await db.commit()
        source.consecutive_failures = row.consecutive_failures if drive_breaker else source.consecutive_failures
        source.enabled = row.enabled
    return auto_disabled


async def sweep_stale_runs() -> int:
    """Mark any log_ssh_fetch_runs left in `running` (a crash/restart mid-fetch) as failed. Called
    once at startup so a run is never stuck `running` forever. Returns the number swept."""
    async with async_session() as db:
        result = await db.execute(
            update(LogSshFetchRun)
            .where(LogSshFetchRun.status == LogSshFetchRunStatus.running)
            .values(status=LogSshFetchRunStatus.failed, phase=LogSshFetchPhase.done,
                    error="Interrupted by server restart", finished_at=datetime.now(timezone.utc))
        )
        await db.commit()
        return result.rowcount or 0


async def fetch_now(db: AsyncSession, customer_code: str, *, source_id: UUID | None = None,
                    mode: LogSshFetchMode = LogSshFetchMode.incremental,
                    from_ts: datetime | None = None, enabled_only: bool = False,
                    disabled_only: bool = False, skip_if_busy: bool = False,
                    drive_breaker: bool = False, force_remote: bool = False,
                    on_progress: ProgressCb | None = None) -> dict:
    """Pull from the targeted source(s). Stitching is NOT triggered here — see the module docstring.

    Each source is fetched under a per-host advisory lock (_host_lock): `skip_if_busy=True` (the
    poller) skips a host another fetch already holds and records it under agg["skipped"];
    `skip_if_busy=False` (on-demand) waits up to ssh_fetch_lock_wait_seconds. Per-source failures are
    isolated (one unreachable server doesn't abort the others) and recorded on that source's
    last_error; a reachable source updates last_ok_at. The caller's `db` is used only for loading
    sources — it is released (rollback) before the network loop so no pooled connection is held
    across the SFTP transfer. Returns aggregate stats for the pull.

    `on_progress` (the tracked endpoint passes one; the poller doesn't) is called with keyword fields
    — phase / files_considered / progress — at each stage so the run row reflects live progress."""
    sources = await _load_sources(db, customer_code, source_id,
                                  enabled_only=enabled_only, disabled_only=disabled_only)
    agg = {"customer_code": customer_code, "mode": mode.value, "sources": len(sources),
           "files_considered": 0, "files_fetched": 0, "bytes_fetched": 0,
           "entries_ingested": 0, "objects_queued": 0,
           "content_skipped": 0, "io_skipped": 0, "vanished": 0, "changed": 0,
           "by_source": [], "errors": []}

    async def _regrouping() -> None:
        if on_progress is not None:
            await on_progress(phase=LogSshFetchPhase.regrouping)

    if not sources:
        return agg

    # timestamp mode: if Postgres already covers from_ts, don't touch the servers at all — UNLESS this
    # is an explicit manual request (force_remote), which must always pull from the server (an outage
    # resume: old local data exists, so the coverage check would wrongly suppress it).
    if mode == LogSshFetchMode.timestamp and from_ts is not None and not force_remote:
        local_min = await _local_min_ts(db, customer_code)
        if local_min is not None and from_ts >= local_min:
            agg["already_local"] = True
            return agg

    # Release the caller's pooled connection before the (slow) network loop — _fetch_source and the
    # bookkeeping below use their own short sessions, so nothing is pinned across the SFTP transfer.
    # Detach the loaded `sources` FIRST: rollback() would otherwise expire them, and accessing an
    # expired attribute later (e.g. source.host in _host_lock) would attempt sync IO in the async
    # context (MissingGreenlet). Detached instances keep their already-loaded column values.
    db.expunge_all()
    await db.rollback()

    # running cumulative totals across already-completed sources, so per-source hooks can report a
    # global "so far" while a later source is still mid-flight.
    base = {"considered": 0, "bytes": 0, "entries": 0}
    for idx, source in enumerate(sources):
        on_listed = on_file = None
        if on_progress is not None:
            def _prog(done: int, total: int, current_file: str | None,
                      *, _name=source.name, _idx=idx) -> dict:
                return {"current_source": _name, "source_index": _idx + 1, "sources_total": len(sources),
                        "files_total": total, "files_done": done, "current_file": current_file,
                        "bytes_so_far": base["bytes"], "entries_so_far": base["entries"]}

            async def on_listed(total: int, *, _prog=_prog) -> None:
                await on_progress(phase=LogSshFetchPhase.fetching,
                                  files_considered=base["considered"] + total,
                                  progress=_prog(0, total, None))

            async def on_file(done: int, total: int, current_file: str,
                              src_bytes: int, src_entries: int, *, _name=source.name, _idx=idx) -> None:
                await on_progress(
                    phase=LogSshFetchPhase.fetching,
                    files_considered=base["considered"] + total,
                    progress={"current_source": _name, "source_index": _idx + 1,
                              "sources_total": len(sources), "files_total": total, "files_done": done,
                              "current_file": current_file,
                              "bytes_so_far": base["bytes"] + src_bytes,
                              "entries_so_far": base["entries"] + src_entries})

        # What this source owes if this fetch cannot apply a start: its own choice, or the one
        # it was already carrying. Worked out before the fetch so every way out stores it.
        pending_start: _Start = (source.pending_start_mode, source.pending_start_from)
        not_applied = _start_still_owed(mode, from_ts, pending_start, was_applied=False)
        try:
            # A kind that is switched off, or a queue-only kind while the queue is off, is not
            # fetched. Reported as a skip, not raised: the server is fine, so this must not
            # feed its failure counter and switch the source off after ten polls.
            try:
                _refuse_switched_off_kind(source)
                _refuse_queue_only_inline(source)
            except SourceNotFetched as refused:
                agg.setdefault("skipped", []).append({"source": source.name, "reason": str(refused)})
                continue
            # Backpressure: in queue mode the fetcher no longer waits for the database, so nothing
            # else stops it downloading faster than the parse worker drains. Skip the source for
            # this tick rather than piling more bytes onto a disk that is already struggling.
            if settings.log_parse_worker_enabled and await _queue_backlog_exceeded(customer_code):
                agg.setdefault("skipped", []).append(
                    {"source": source.name,
                     "reason": f"ingest queue backlog exceeds {settings.log_parse_queue_max_pending}"})
                continue
            async with _host_lock(source, skip_if_busy=skip_if_busy) as got:
                if not got:  # poller: another fetch holds this host — skip, pick it up next tick
                    agg.setdefault("skipped", []).append(
                        {"source": source.name, "reason": "another fetch for this host is in progress"})
                    continue
                start_mode, start_from = _start_to_apply(source, mode, from_ts)
                stats = await _fetch_source(source, start_mode, start_from,
                                            on_listed=on_listed, on_file=on_file)
            # lock released; record success (+ reset breaker when driven by the poller).
            # A file that vanished mid-poll was not marked as read, so a start is still owed.
            await _record_success(
                source, drive_breaker=drive_breaker,
                start_owed=_start_still_owed(mode, from_ts, pending_start,
                                             was_applied=not stats.get("vanished")))
            agg["by_source"].append(stats)
            agg["files_considered"] += stats["files_considered"]
            agg["files_fetched"] += stats["files_fetched"]
            agg["bytes_fetched"] += stats["bytes_fetched"]
            agg["entries_ingested"] += stats["entries_ingested"]
            agg["objects_queued"] += stats.get("objects_queued", 0)
            agg["content_skipped"] += stats.get("content_skipped", 0)
            agg["io_skipped"] += stats.get("io_skipped", 0)
            agg["vanished"] += stats.get("vanished", 0)
            agg["changed"] += stats.get("changed", 0)
            base["considered"] += stats["files_considered"]
            base["bytes"] += stats["bytes_fetched"]
            base["entries"] += stats["entries_ingested"]
        except WaitingForFiles as waiting:
            # Not a failure: the server answered and this kind's folder or file is not there
            # yet. The source stays enabled and the next poll looks again.
            await _record_waiting(source, str(waiting), drive_breaker=drive_breaker,
                                  start_owed=not_applied)
            agg.setdefault("waiting", []).append({"source": source.name, "reason": str(waiting)})
        except Exception as exc:  # isolate one bad server
            logger.exception("SSH fetch failed for source %s/%s", customer_code, source.name)
            auto_disabled = await _record_failure(source, exc, drive_breaker=drive_breaker,
                                                  start_owed=not_applied)
            agg["errors"].append({"source": source.name, "error": str(exc)})
            if auto_disabled:
                agg.setdefault("auto_disabled", []).append(source.name)

    # NOTE: no Stage 2 call here. Stage 1 writes a log_regroup_pending ticket in the same transaction
    # as its entries, and the stitch worker (app/services/workers/log_stitch_worker.py) owns draining
    # that queue. Transport has no business knowing stitching exists — and when every producer had to
    # remember this call, any new ingestion path that forgot it silently left data unstitched.
    await _regrouping()
    return agg


async def run_ssh_fetch_tracked(run_id: UUID, customer_code: str, source_id: UUID | None,
                                mode: LogSshFetchMode, from_ts: datetime | None) -> None:
    """Background entry point for POST /logs/fetch-remote: run fetch_now and record the outcome on the
    log_ssh_fetch_runs row so the frontend can poll it. Own session; never raises (no caller to
    catch) — failures land as status=failed with the error text."""
    async def _cb(**fields) -> None:  # live progress writer bound to this run
        await _write_progress(run_id, **fields)

    async with async_session() as db:
        try:
            # Manual/on-demand semantics: always hit the server (force_remote) and, for a "fetch all"
            # (source_id is None), only touch disabled sources — the poller owns the enabled ones.
            stats = await fetch_now(db, customer_code, source_id=source_id, mode=mode,
                                    from_ts=from_ts, disabled_only=(source_id is None),
                                    force_remote=True, on_progress=_cb)
            # The run reports the PULL only. Stitching is now owned by the stitch worker and happens
            # after this run completes, so a stitch failure is no longer this run's outcome — it is
            # visible on log_regroup_pending (attempts / last_error / abandoned_at) and via
            # GET /logs/regroup/status instead.
            values = dict(
                status=LogSshFetchRunStatus.completed,
                phase=LogSshFetchPhase.done,
                files_considered=stats.get("files_considered"),
                files_fetched=stats.get("files_fetched"),
                bytes_fetched=stats.get("bytes_fetched"),
                entries_ingested=stats.get("entries_ingested"),
                error=None,
                result=stats, finished_at=datetime.now(timezone.utc),
            )
        except asyncio.CancelledError:
            # shutdown (or an explicit cancel) — mark the run terminal on a fresh session, then
            # re-raise. The startup sweep is the backstop if this best-effort write can't complete.
            logger.info("Tracked SSH fetch cancelled (run=%s customer=%s)", run_id, customer_code)
            try:
                async with async_session() as db2:
                    # only if still running — never overwrite an operator 'cancelled' terminal state
                    await db2.execute(update(LogSshFetchRun).where(
                        LogSshFetchRun.id == run_id,
                        LogSshFetchRun.status == LogSshFetchRunStatus.running).values(
                        status=LogSshFetchRunStatus.failed, phase=LogSshFetchPhase.done,
                        error="Cancelled by server shutdown", finished_at=datetime.now(timezone.utc)))
                    await db2.commit()
            except Exception:
                logger.warning("could not mark cancelled run %s failed", run_id, exc_info=True)
            raise
        except Exception as exc:
            logger.exception("Tracked SSH fetch failed (run=%s customer=%s)", run_id, customer_code)
            await db.rollback()
            values = dict(status=LogSshFetchRunStatus.failed, phase=LogSshFetchPhase.done,
                          error=str(exc), finished_at=datetime.now(timezone.utc))
        await db.execute(update(LogSshFetchRun).where(LogSshFetchRun.id == run_id).values(**values))
        await db.commit()
