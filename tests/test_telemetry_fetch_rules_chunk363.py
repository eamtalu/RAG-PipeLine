"""Chunk 363: how the fetcher treats a source of the handheld telemetry kind.

Two rules, reached only by a source whose kind asks for them; a WMS source takes the path it
always took, and one test here pins that.

1. Complete lines only. The fetcher takes everything up to the end of a file, including a last
   line the server is still writing. For the WMS log that is today's behaviour and stays. For
   telemetry it would lose the event: the first half is checkpointed past, the second half
   arrives alone, and neither is JSON. So for the ACTIVE telemetry file the range, and the
   checkpoint, stop at the last newline. A rotated copy (`name.1`, `name.2`) will not grow again,
   so it is taken to its end even without a final newline.

2. Queue only. With the parse queue switched off the fetcher parses inline, with the WMS parser.
   A telemetry source is refused before any connection, download or checkpoint, and the refusal
   is reported as a skip, not counted as a failure of the server.
"""

import uuid

import pytest
from sqlalchemy import delete, select, text

from app.settings import settings
from app.config.database import async_session
from app.persistence.models.log_source_object import LogSourceObject
from app.persistence.models.log_ssh_fetch_run import LogSshFetchMode
from app.persistence.models.log_ssh_source import LogSshSource
from app.services.mnp_log_ingestion.remote import remote_fetcher
from app.services.source_ingestion import log_formats

from tests.test_ssh_hardening_chunk2 import _patch_sftp

CC = "TEST_CHUNK363"
ACTIVE = "C:/logs/Telemetry/TelemetryLog.txt"
ROTATED = "C:/logs/Telemetry/TelemetryLog.txt.1"

A, B, C = b'{"seq":1}\n', b'{"seq":2}\n', b'{"seq":3}\n'
D_HALF, D_REST = b'{"seq":4,"ev', b'ent":"net.call"}\n'
D = D_HALF + D_REST


async def _make_source(log_format: str) -> LogSshSource:
    src = LogSshSource(
        customer_code=CC, name=f"src-{uuid.uuid4().hex[:8]}",
        host=f"h-{uuid.uuid4().hex[:6]}.example", username="svc",
        remote_log_dir="C:/logs/Telemetry", file_glob="TelemetryLog.txt*", log_format=log_format)
    async with async_session() as s:
        s.add(src)
        await s.commit()
        await s.refresh(src)
    return src


async def _cleanup() -> None:
    async with async_session() as s:
        await s.execute(delete(LogSourceObject).where(LogSourceObject.customer_code == CC))
        await s.execute(delete(LogSshSource).where(LogSshSource.customer_code == CC))
        await s.commit()


@pytest.fixture
async def telemetry_source(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "handheld_telemetry_sources_enabled", True)
    monkeypatch.setattr(settings, "log_parse_worker_enabled", True)
    monkeypatch.setattr(settings, "upload_dir", tmp_path)
    await _cleanup()
    yield await _make_source(log_formats.HANDHELD_TELEMETRY)
    await _cleanup()


@pytest.fixture
async def wms_source(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "log_parse_worker_enabled", True)
    monkeypatch.setattr(settings, "upload_dir", tmp_path)
    await _cleanup()
    yield await _make_source(log_formats.WMS_SERVER_LOG)
    await _cleanup()


async def _poll(src, mode=LogSshFetchMode.incremental) -> dict:
    return await remote_fetcher._fetch_source(src, mode, None)


async def _ranges(tmp_path, path: str | None = None) -> list[tuple[int, int, bytes]]:
    """Every queued range in the order it was written: (start, end, the bytes saved for it)."""
    async with async_session() as s:
        rows = (await s.execute(
            select(LogSourceObject).where(LogSourceObject.customer_code == CC)
            .order_by(LogSourceObject.created_at))).scalars().all()
    return [(r.start_offset, r.end_offset, (tmp_path / r.storage_key).read_bytes())
            for r in rows if path is None or r.remote_path == path]


async def _offset(src, path: str) -> int:
    return (await remote_fetcher._load_ckpts(src))[path][2]


# =============================================================== what each kind asks for
def test_only_the_telemetry_kind_asks_for_the_two_rules():
    wms = log_formats.traits_of(log_formats.WMS_SERVER_LOG)
    telemetry = log_formats.traits_of(log_formats.HANDHELD_TELEMETRY)

    assert (wms.checkpoints_complete_lines, wms.is_queue_only) == (False, False)
    assert (telemetry.checkpoints_complete_lines, telemetry.is_queue_only) == (True, True)
    # a kind nobody described gets no special treatment from the fetcher; the parse worker
    # abandons its ranges by name (chunk 361)
    assert log_formats.traits_of("no_such_kind") == wms


def test_a_rotated_copy_is_told_from_the_active_file_by_its_numeric_suffix():
    assert remote_fetcher._is_rotated_copy("C:/logs/Telemetry/TelemetryLog.txt.1")
    assert remote_fetcher._is_rotated_copy("C:/logs/Telemetry/TelemetryLog.txt.100")
    assert not remote_fetcher._is_rotated_copy("C:/logs/Telemetry/TelemetryLog.txt")
    assert not remote_fetcher._is_rotated_copy("C:/logs.2/Telemetry/TelemetryLog.txt")


# =============================================================== rule 1: complete lines only
async def test_a_half_written_line_is_left_for_the_poll_that_sees_it_whole(
        telemetry_source, monkeypatch, tmp_path):
    src = telemetry_source
    files = {ACTIVE: (A + B, 1000.0)}
    _patch_sftp(monkeypatch, files)

    # poll 1: the file ends with a complete line -> everything is taken
    assert (await _poll(src))["objects_queued"] == 1
    assert await _offset(src, ACTIVE) == len(A + B)

    # poll 2: a new complete line, then a line the server is still writing
    files[ACTIVE] = (A + B + C + D_HALF, 1001.0)
    assert (await _poll(src))["objects_queued"] == 1
    assert await _offset(src, ACTIVE) == len(A + B + C), "the checkpoint stops at the last newline"

    # poll 3: the line is complete now -> it is read whole, once
    files[ACTIVE] = (A + B + C + D, 1002.0)
    assert (await _poll(src))["objects_queued"] == 1
    assert await _offset(src, ACTIVE) == len(A + B + C + D)

    ranges = await _ranges(tmp_path)
    assert [data for _, _, data in ranges] == [A + B, C, D]
    assert all(data.endswith(b"\n") for _, _, data in ranges), "no range may end inside a line"
    assert b"".join(data for _, _, data in ranges) == A + B + C + D, "nothing lost, nothing twice"
    assert [(start, end) for start, end, _ in ranges] == [
        (0, len(A + B)), (len(A + B), len(A + B + C)), (len(A + B + C), len(A + B + C + D))]


async def test_new_bytes_with_no_complete_line_queue_nothing_and_move_nothing(
        telemetry_source, monkeypatch, tmp_path):
    src = telemetry_source
    files = {ACTIVE: (A, 1000.0)}
    _patch_sftp(monkeypatch, files)
    await _poll(src)

    files[ACTIVE] = (A + D_HALF, 1001.0)
    stats = await _poll(src)

    assert stats["objects_queued"] == 0
    assert await _offset(src, ACTIVE) == len(A)
    assert len(await _ranges(tmp_path)) == 1

    # and it is picked up in full when it completes
    files[ACTIVE] = (A + D, 1002.0)
    await _poll(src)
    assert [data for _, _, data in await _ranges(tmp_path)] == [A, D]


async def test_a_first_poll_that_lands_inside_a_line_takes_only_the_complete_lines(
        telemetry_source, monkeypatch, tmp_path):
    src = telemetry_source
    _patch_sftp(monkeypatch, {ACTIVE: (A + B + D_HALF, 1000.0)})

    await _poll(src)

    assert [data for _, _, data in await _ranges(tmp_path)] == [A + B]
    assert await _offset(src, ACTIVE) == len(A + B)


async def test_an_unchanged_file_with_a_held_back_tail_is_not_downloaded_again(
        telemetry_source, monkeypatch, tmp_path):
    src = telemetry_source
    _patch_sftp(monkeypatch, {ACTIVE: (A + D_HALF, 1000.0)})
    await _poll(src)

    again = await _poll(src)

    assert again["files_fetched"] == 0 and again["objects_queued"] == 0


async def test_a_rotated_copy_is_taken_to_its_end_even_without_a_final_newline(
        telemetry_source, monkeypatch, tmp_path):
    """It will not grow again, so holding its last line back would lose it for good."""
    src = telemetry_source
    last_line_without_newline = b'{"seq":9}'
    _patch_sftp(monkeypatch, {ROTATED: (A + last_line_without_newline, 900.0)})

    await _poll(src)

    assert [data for _, _, data in await _ranges(tmp_path)] == [A + last_line_without_newline]
    assert await _offset(src, ROTATED) == len(A + last_line_without_newline)


async def test_a_held_back_line_is_not_lost_when_the_file_rotates_before_the_next_poll(
        telemetry_source, monkeypatch, tmp_path):
    src = telemetry_source
    files = {ACTIVE: (A + D_HALF, 1000.0)}
    _patch_sftp(monkeypatch, files)
    await _poll(src)                                   # A taken, half of D held back

    # the server finishes D, rotates the file, and starts a new active one
    files.clear()
    files.update({ROTATED: (A + D, 1001.0), ACTIVE: (B, 1002.0)})
    await _poll(src)

    rotated = b"".join(data for _, _, data in await _ranges(tmp_path, ROTATED))
    assert D in rotated, "the line that was held back must arrive through the rotated copy"
    assert [data for _, _, data in await _ranges(tmp_path, ACTIVE)][-1] == B
    assert all(data.endswith(b"\n") for _, _, data in await _ranges(tmp_path))


async def test_a_full_re_read_also_stops_at_the_last_complete_line(
        telemetry_source, monkeypatch, tmp_path):
    src = telemetry_source
    _patch_sftp(monkeypatch, {ACTIVE: (A + B + D_HALF, 1000.0)})
    await _poll(src)

    await _poll(src, LogSshFetchMode.full)

    assert [data for _, _, data in await _ranges(tmp_path)] == [A + B, A + B]
    assert await _offset(src, ACTIVE) == len(A + B)


# =============================================================== the WMS path is untouched
async def test_a_wms_source_still_takes_the_file_to_its_end(wms_source, monkeypatch, tmp_path):
    """Pinned on purpose: the server log's checkpoint behaviour is not changed in this rollout."""
    src = wms_source
    half = b"2026-08-05 12:00:00,000 (USER) [1] DEBUG Server.Lo"
    whole = b"2026-08-05 11:59:59,000 (USER) [1] INFO  Server.Logger Method - done\n"
    _patch_sftp(monkeypatch, {ACTIVE: (whole + half, 1000.0)})

    await _poll(src)

    assert [data for _, _, data in await _ranges(tmp_path)] == [whole + half]
    assert await _offset(src, ACTIVE) == len(whole + half)


# =============================================================== rule 2: queue only
async def test_with_the_queue_off_a_telemetry_source_is_refused_before_any_connection(
        telemetry_source, monkeypatch, tmp_path):
    src = telemetry_source
    monkeypatch.setattr(settings, "log_parse_worker_enabled", False)
    opened = {"n": 0}

    def _count_opens(path):
        opened["n"] += 1
    connected = {"n": 0}
    _patch_sftp(monkeypatch, {ACTIVE: (A, 1000.0)}, before_open=_count_opens)
    real_sftp = remote_fetcher.ssh_client.sftp

    def _spy_sftp(source):
        connected["n"] += 1
        return real_sftp(source)
    monkeypatch.setattr(remote_fetcher.ssh_client, "sftp", _spy_sftp)

    with pytest.raises(remote_fetcher.QueueOnlyLogFormat) as err:
        await _poll(src)

    assert log_formats.HANDHELD_TELEMETRY in str(err.value)
    assert connected["n"] == 0 and opened["n"] == 0
    assert await remote_fetcher._load_ckpts(src) == {}
    assert await _ranges(tmp_path) == []


async def test_fetch_now_reports_the_refusal_as_a_skip_and_not_as_a_failing_server(
        telemetry_source, monkeypatch, tmp_path):
    src = telemetry_source
    monkeypatch.setattr(settings, "log_parse_worker_enabled", False)
    _patch_sftp(monkeypatch, {ACTIVE: (A, 1000.0)})

    async with async_session() as s:
        agg = await remote_fetcher.fetch_now(s, CC, source_id=src.id, drive_breaker=True)

    assert agg["errors"] == []
    assert [x["source"] for x in agg["skipped"]] == [src.name]
    assert "queue" in agg["skipped"][0]["reason"].lower()
    async with async_session() as s:
        row = await s.get(LogSshSource, src.id)
    assert row.consecutive_failures == 0 and row.last_error is None
    assert await _ranges(tmp_path) == []


async def test_with_the_queue_off_a_wms_source_still_ingests_inline(wms_source, monkeypatch):
    src = wms_source
    monkeypatch.setattr(settings, "log_parse_worker_enabled", False)
    seen = []

    async def _fake_ingest(source, remote_path, data):
        seen.append(data)
        return data.count(b"\n")
    monkeypatch.setattr(remote_fetcher, "_ingest_chunk", _fake_ingest)
    _patch_sftp(monkeypatch, {ACTIVE: (b"line1\nline2\n", 1000.0)})

    stats = await _poll(src)

    assert stats["entries_ingested"] == 2 and seen == [b"line1\nline2\n"]


# =============================================================== review fixes (Codex, 18 Dec)
# --- 1. "start from now" (seed) must also stop at a record boundary
async def test_seeding_inside_a_line_starts_at_the_last_complete_line(
        telemetry_source, monkeypatch, tmp_path):
    """Seed ingests nothing and marks the file as read. Marked at raw end of file, the event
    being written at that moment is lost: its second half arrives alone and is not JSON."""
    src = telemetry_source
    files = {ACTIVE: (A + B + D_HALF, 1000.0)}
    _patch_sftp(monkeypatch, files)

    await _poll(src, LogSshFetchMode.seed)

    assert await _ranges(tmp_path) == [], "seed must not ingest anything"
    assert await _offset(src, ACTIVE) == len(A + B)

    files[ACTIVE] = (A + B + D + C, 1001.0)
    await _poll(src)

    assert [data for _, _, data in await _ranges(tmp_path)] == [D + C], "the first new event, whole"


async def test_seeding_a_file_that_ends_with_a_complete_line_starts_at_its_end(
        telemetry_source, monkeypatch, tmp_path):
    src = telemetry_source
    _patch_sftp(monkeypatch, {ACTIVE: (A + B, 1000.0)})

    await _poll(src, LogSshFetchMode.seed)

    assert await _offset(src, ACTIVE) == len(A + B)


async def test_seeding_a_file_that_is_one_unfinished_line_starts_at_zero(
        telemetry_source, monkeypatch, tmp_path):
    src = telemetry_source
    _patch_sftp(monkeypatch, {ACTIVE: (D_HALF, 1000.0)})

    await _poll(src, LogSshFetchMode.seed)

    assert await _offset(src, ACTIVE) == 0


async def test_seeding_finds_a_line_end_that_lies_several_read_blocks_back(
        telemetry_source, monkeypatch, tmp_path):
    src = telemetry_source
    monkeypatch.setattr(remote_fetcher, "_SEED_SCAN_BLOCK_BYTES", 8)
    long_unfinished_line = b'{"seq":4,"text":"' + b"x" * 100
    _patch_sftp(monkeypatch, {ACTIVE: (A + B + long_unfinished_line, 1000.0)})

    await _poll(src, LogSshFetchMode.seed)

    assert await _offset(src, ACTIVE) == len(A + B)


async def test_seeding_a_rotated_copy_marks_all_of_it_as_read(
        telemetry_source, monkeypatch, tmp_path):
    src = telemetry_source
    final_line_without_newline = b'{"seq":9}'
    _patch_sftp(monkeypatch, {ROTATED: (A + final_line_without_newline, 900.0)})

    await _poll(src, LogSshFetchMode.seed)

    assert await _offset(src, ROTATED) == len(A + final_line_without_newline)


async def test_a_wms_source_is_still_seeded_at_the_raw_end_of_the_file(
        wms_source, monkeypatch, tmp_path):
    src = wms_source
    _patch_sftp(monkeypatch, {ACTIVE: (b"line1\nline2\nhalf", 1000.0)})

    await _poll(src, LogSshFetchMode.seed)

    assert await _offset(src, ACTIVE) == len(b"line1\nline2\nhalf")


# --- 2. a small file replaced by another: the head fingerprint is not trusted below 4 KiB
X, Y, Z = b'{"seq":7}\n', b'{"seq":8}\n', b'{"seq":9}\n'   # same lengths as A, B, C


async def test_a_small_file_replaced_by_one_of_the_same_size_is_read_again(
        telemetry_source, monkeypatch, tmp_path):
    src = telemetry_source
    files = {ACTIVE: (A + B, 1000.0)}
    _patch_sftp(monkeypatch, files)
    await _poll(src)

    files[ACTIVE] = (X + Y, 1001.0)                       # other content, same size
    await _poll(src)

    assert [data for _, _, data in await _ranges(tmp_path)] == [A + B, X + Y]


async def test_a_small_file_replaced_with_the_same_size_and_the_same_time_is_read_again(
        telemetry_source, monkeypatch, tmp_path):
    src = telemetry_source
    files = {ACTIVE: (A + B, 1000.0)}
    _patch_sftp(monkeypatch, files)
    await _poll(src)

    files[ACTIVE] = (X + Y, 1000.0)                       # even the modified time is the same
    await _poll(src)

    assert [data for _, _, data in await _ranges(tmp_path)] == [A + B, X + Y]


async def test_a_small_file_replaced_by_a_larger_one_is_read_from_its_start(
        telemetry_source, monkeypatch, tmp_path):
    """Read from the old offset, the new file would lose X and Y and start wherever 20 falls."""
    src = telemetry_source
    files = {ACTIVE: (A + B, 1000.0)}
    _patch_sftp(monkeypatch, files)
    await _poll(src)

    files[ACTIVE] = (X + Y + Z, 1001.0)
    await _poll(src)

    assert [data for _, _, data in await _ranges(tmp_path)] == [A + B, X + Y + Z]


async def test_a_small_file_that_only_grew_is_not_read_again(
        telemetry_source, monkeypatch, tmp_path):
    """The safe replay must not turn every poll of a young file into a full re-read."""
    src = telemetry_source
    files = {ACTIVE: (A + B, 1000.0)}
    _patch_sftp(monkeypatch, files)
    await _poll(src)

    files[ACTIVE] = (A + B + C, 1001.0)
    await _poll(src)
    unchanged = await _poll(src)

    assert [data for _, _, data in await _ranges(tmp_path)] == [A + B, C]
    assert unchanged["files_fetched"] == 0


async def test_a_small_file_that_grew_past_the_fingerprint_size_is_still_known(
        telemetry_source, monkeypatch, tmp_path):
    src = telemetry_source
    monkeypatch.setattr(settings, "ssh_fingerprint_bytes", 25)
    files = {ACTIVE: (A + B, 1000.0)}                     # 20 bytes: below the fingerprint size
    _patch_sftp(monkeypatch, files)
    await _poll(src)

    files[ACTIVE] = (A + B + C + D, 1001.0)               # now above it, same beginning
    await _poll(src)
    assert [data for _, _, data in await _ranges(tmp_path)] == [A + B, C + D]

    files[ACTIVE] = (X + Y + C + D + Z, 1002.0)           # replaced, larger, other beginning
    await _poll(src)
    assert [data for _, _, data in await _ranges(tmp_path)][-1] == X + Y + C + D + Z


# --- 4. a record longer than one read window
async def test_a_record_longer_than_the_read_window_is_dropped_whole_and_reported(
        telemetry_source, monkeypatch, tmp_path, caplog):
    """Cut at the window, one record would be staged as fragments and parsed as three bad lines."""
    src = telemetry_source
    monkeypatch.setattr(settings, "ssh_max_file_size", 16)
    oversized = b'{"seq":2,"text":"' + b"x" * 40 + b'"}\n'      # 60 bytes: over three windows
    _patch_sftp(monkeypatch, {ACTIVE: (A + oversized + C, 1000.0)})

    with caplog.at_level("CRITICAL"):
        await _poll(src)

    assert [data for _, _, data in await _ranges(tmp_path)] == [A, C]
    assert await _offset(src, ACTIVE) == len(A + oversized + C)
    assert any("longer than the read window" in r.getMessage() for r in caplog.records)


async def test_dropping_an_oversized_record_moves_the_checkpoint_even_when_nothing_follows(
        telemetry_source, monkeypatch, tmp_path):
    src = telemetry_source
    monkeypatch.setattr(settings, "ssh_max_file_size", 16)
    oversized = b'{"seq":2,"text":"' + b"x" * 40 + b'"}\n'
    files = {ACTIVE: (A + oversized, 1000.0)}
    _patch_sftp(monkeypatch, files)

    await _poll(src)
    assert await _offset(src, ACTIVE) == len(A + oversized)

    files[ACTIVE] = (A + oversized + C, 1001.0)
    await _poll(src)
    assert [data for _, _, data in await _ranges(tmp_path)] == [A, C]


# =============================================================== review round 2 (Codex, 18 Dec)
# --- "start from now" must still mean it after the seeded file is renamed by rotation
async def test_a_file_seeded_then_appended_then_rotated_gives_only_what_came_after_the_seed(
        telemetry_source, monkeypatch, tmp_path):
    """A checkpoint belongs to a path. Renamed and grown, the file has no checkpoint under its
    new name, and read from byte zero it would import the history the seed was there to skip."""
    src = telemetry_source
    files = {ACTIVE: (A, 1000.0)}
    _patch_sftp(monkeypatch, files)
    await _poll(src, LogSshFetchMode.seed)

    files.clear()
    files.update({ROTATED: (A + B, 1001.0), ACTIVE: (C, 1002.0)})   # appended, then rotated
    await _poll(src)

    assert [data for _, _, data in await _ranges(tmp_path, ROTATED)] == [B]
    assert [data for _, _, data in await _ranges(tmp_path, ACTIVE)] == [C]
    assert await _offset(src, ROTATED) == len(A + B)


async def test_the_same_holds_for_files_large_enough_to_have_a_head_fingerprint(
        telemetry_source, monkeypatch, tmp_path):
    src = telemetry_source
    monkeypatch.setattr(settings, "ssh_fingerprint_bytes", 8)
    files = {ACTIVE: (A + B, 1000.0)}
    _patch_sftp(monkeypatch, files)
    await _poll(src, LogSshFetchMode.seed)

    files.clear()
    files.update({ROTATED: (A + B + C + D, 1001.0), ACTIVE: (X, 1002.0)})
    await _poll(src)

    assert [data for _, _, data in await _ranges(tmp_path, ROTATED)] == [C + D]
    assert [data for _, _, data in await _ranges(tmp_path, ACTIVE)] == [X]


async def test_a_small_file_seeded_then_rotated_without_growing_gives_nothing(
        telemetry_source, monkeypatch, tmp_path):
    src = telemetry_source
    files = {ACTIVE: (A + B, 1000.0)}
    _patch_sftp(monkeypatch, files)
    await _poll(src, LogSshFetchMode.seed)

    files.clear()
    files.update({ROTATED: (A + B, 1000.0), ACTIVE: (C, 1002.0)})
    await _poll(src)

    assert await _ranges(tmp_path, ROTATED) == []
    assert await _offset(src, ROTATED) == len(A + B)
    again = await _poll(src)
    assert again["files_fetched"] == 0, "the rotated copy is known now and is not looked at again"


async def test_an_ordinary_rotation_of_a_grown_file_reads_only_its_new_tail(
        telemetry_source, monkeypatch, tmp_path):
    src = telemetry_source
    files = {ACTIVE: (A + D_HALF, 1000.0)}
    _patch_sftp(monkeypatch, files)
    await _poll(src)                                       # A read, half of D held back

    files.clear()
    files.update({ROTATED: (A + D + B, 1001.0), ACTIVE: (C, 1002.0)})
    await _poll(src)

    assert [data for _, _, data in await _ranges(tmp_path, ROTATED)] == [D + B]


async def test_a_file_that_does_not_begin_like_a_checkpointed_one_is_read_from_its_start(
        telemetry_source, monkeypatch, tmp_path):
    """The resume is only for a verified match; anything else is a new file."""
    src = telemetry_source
    files = {ACTIVE: (A + B, 1000.0)}
    _patch_sftp(monkeypatch, files)
    await _poll(src)

    files.clear()
    files.update({ROTATED: (X + Y + Z, 1001.0), ACTIVE: (C, 1002.0)})   # not A + B continued
    await _poll(src)

    assert [data for _, _, data in await _ranges(tmp_path, ROTATED)] == [X + Y + Z]


async def test_a_file_shorter_than_the_checkpointed_one_is_never_taken_for_its_continuation(
        telemetry_source, monkeypatch, tmp_path):
    src = telemetry_source
    files = {ACTIVE: (A + B + C, 1000.0)}
    _patch_sftp(monkeypatch, files)
    await _poll(src)

    files.clear()
    files.update({ROTATED: (A + B, 1001.0), ACTIVE: (Z, 1002.0)})       # same start, but shorter
    await _poll(src)

    assert [data for _, _, data in await _ranges(tmp_path, ROTATED)] == [A + B]


async def test_a_full_re_read_ignores_the_resume_and_reads_from_the_start(
        telemetry_source, monkeypatch, tmp_path):
    src = telemetry_source
    files = {ACTIVE: (A, 1000.0)}
    _patch_sftp(monkeypatch, files)
    await _poll(src, LogSshFetchMode.seed)

    files.clear()
    files.update({ROTATED: (A + B, 1001.0)})
    await _poll(src, LogSshFetchMode.full)

    assert [data for _, _, data in await _ranges(tmp_path, ROTATED)] == [A + B]


async def test_the_match_is_checked_on_the_handle_the_bytes_are_read_from(
        telemetry_source, monkeypatch, tmp_path):
    """If the path is swapped between the plan and the download, the handle that is read from
    decides: the swapped-in file does not begin like the checkpointed one, so it is read whole."""
    src = telemetry_source
    files = {ACTIVE: (A, 1000.0)}
    swap = {"armed": False, "opens": 0}

    def _swap_before_the_download(path):
        if swap["armed"] and path == ROTATED:
            swap["opens"] += 1
            if swap["opens"] == 2:                         # 1 = the probe, 2 = the download
                files[ROTATED] = (X + Y, 1001.0)           # same size as A + B, other content
    _patch_sftp(monkeypatch, files, before_open=_swap_before_the_download)
    await _poll(src, LogSshFetchMode.seed)

    files.clear()
    files.update({ROTATED: (A + B, 1001.0)})
    swap["armed"] = True
    await _poll(src)

    assert [data for _, _, data in await _ranges(tmp_path, ROTATED)] == [X + Y]


async def test_a_wms_source_seeded_then_rotated_is_still_read_as_before(
        wms_source, monkeypatch, tmp_path):
    """Pinned: the server log's rotation handling is not changed in this rollout."""
    src = wms_source
    files = {ACTIVE: (b"line1\n", 1000.0)}
    _patch_sftp(monkeypatch, files)
    await _poll(src, LogSshFetchMode.seed)

    files.clear()
    files.update({ROTATED: (b"line1\nline2\n", 1001.0)})
    await _poll(src)

    assert [data for _, _, data in await _ranges(tmp_path, ROTATED)] == [b"line1\nline2\n"]


# --- an oversized record that is still being written when a poll ends
async def test_an_oversized_record_spanning_two_polls_never_leaves_a_fragment(
        telemetry_source, monkeypatch, tmp_path):
    src = telemetry_source
    monkeypatch.setattr(settings, "ssh_max_file_size", 16)
    first_part = b'{"seq":2,"text":"' + b"x" * 30                  # 47 bytes, no newline yet
    oversized = first_part + b"x" * 10 + b'"}\n'
    files = {ACTIVE: (A + first_part, 1000.0)}
    _patch_sftp(monkeypatch, files)

    await _poll(src)
    assert [data for _, _, data in await _ranges(tmp_path)] == [A]
    assert await _offset(src, ACTIVE) == len(A), "the checkpoint stays at the record's start"

    files[ACTIVE] = (A + oversized + C, 1001.0)
    await _poll(src)

    assert [data for _, _, data in await _ranges(tmp_path)] == [A, C]
    assert await _offset(src, ACTIVE) == len(A + oversized + C)


# =============================================================== review round 3 (Codex, 18 Dec)
# The resume after a rename compared only the head fingerprint (the first ssh_fingerprint_bytes)
# and then trusted a checkpoint that could lie far beyond it. Two files that begin alike but
# differ afterwards were taken for one, and the bytes up to the old offset were skipped. Now the
# checkpoint stores a content check over EVERY byte it has passed, and a resume needs that check
# to match on the file being read.
S = b'{"seq":0}\n'      # a first line two different files share


async def test_two_files_that_begin_alike_but_differ_afterwards_are_not_taken_for_one(
        telemetry_source, monkeypatch, tmp_path):
    src = telemetry_source
    monkeypatch.setattr(settings, "ssh_fingerprint_bytes", len(S))     # the head covers S only
    files = {ACTIVE: (S + A + B, 1000.0)}
    _patch_sftp(monkeypatch, files)
    await _poll(src)                                                   # read to offset 30

    other_file = S + X + Y + C                                         # same head, other events
    files.clear()
    files.update({ROTATED: (other_file, 1001.0), ACTIVE: (D, 1002.0)})
    await _poll(src)

    assert [data for _, _, data in await _ranges(tmp_path, ROTATED)] == [other_file], \
        "X and Y lie before the old offset and must not be skipped"
    assert await _offset(src, ROTATED) == len(other_file)


async def test_a_checkpoint_without_a_content_check_is_never_resumed_from(
        telemetry_source, monkeypatch, tmp_path):
    """A checkpoint written before the check existed proves nothing beyond its head."""
    src = telemetry_source
    files = {ACTIVE: (A, 1000.0)}
    _patch_sftp(monkeypatch, files)
    await _poll(src)
    async with async_session() as s:
        await s.execute(text("UPDATE log_ssh_file_checkpoints SET consumed_checksum = NULL "
                             "WHERE source_id = :id"), {"id": src.id})
        await s.commit()

    files.clear()
    files.update({ROTATED: (A + B, 1001.0), ACTIVE: (C, 1002.0)})
    await _poll(src)

    assert [data for _, _, data in await _ranges(tmp_path, ROTATED)] == [A + B]


async def test_the_content_check_covers_bytes_read_over_several_polls(
        telemetry_source, monkeypatch, tmp_path):
    src = telemetry_source
    files = {ACTIVE: (A, 1000.0)}
    _patch_sftp(monkeypatch, files)
    await _poll(src)
    files[ACTIVE] = (A + B + D_HALF, 1001.0)
    await _poll(src)                                                   # B read, half of D held

    files.clear()
    files.update({ROTATED: (A + B + D + C, 1002.0), ACTIVE: (X, 1003.0)})
    await _poll(src)

    assert [data for _, _, data in await _ranges(tmp_path, ROTATED)] == [D + C]


async def test_a_file_that_differs_only_in_the_middle_of_what_was_read_is_read_again(
        telemetry_source, monkeypatch, tmp_path):
    """Same head, same length, same last line before the old offset: only a check over every
    byte can tell these two apart."""
    src = telemetry_source
    monkeypatch.setattr(settings, "ssh_fingerprint_bytes", len(S))
    files = {ACTIVE: (S + A + B, 1000.0)}
    _patch_sftp(monkeypatch, files)
    await _poll(src)

    files.clear()
    files.update({ROTATED: (S + X + B + C, 1001.0), ACTIVE: (D, 1002.0)})   # A became X
    await _poll(src)

    assert [data for _, _, data in await _ranges(tmp_path, ROTATED)] == [S + X + B + C]


async def test_the_content_check_still_holds_after_an_oversized_record_was_dropped(
        telemetry_source, monkeypatch, tmp_path):
    src = telemetry_source
    monkeypatch.setattr(settings, "ssh_max_file_size", 16)
    oversized = b'{"seq":2,"text":"' + b"x" * 40 + b'"}\n'
    files = {ACTIVE: (A + oversized + C, 1000.0)}
    _patch_sftp(monkeypatch, files)
    await _poll(src)

    files.clear()
    files.update({ROTATED: (A + oversized + C + B, 1001.0), ACTIVE: (X, 1002.0)})
    await _poll(src)

    assert [data for _, _, data in await _ranges(tmp_path, ROTATED)] == [B]


def test_the_content_check_of_a_whole_is_the_check_of_its_parts_in_order():
    whole = remote_fetcher._extend_content_check(remote_fetcher._EMPTY_CONTENT_CHECK, A + B + C)
    in_parts = remote_fetcher._EMPTY_CONTENT_CHECK
    for part in (A, B, C):
        in_parts = remote_fetcher._extend_content_check(in_parts, part)

    assert in_parts == whole and len(whole) == 16
    other_order = remote_fetcher._extend_content_check(
        remote_fetcher._EMPTY_CONTENT_CHECK, A + C + B)
    assert other_order != whole


# =============================================================== review round 4 (Codex, 18 Dec)
# Two shortcuts of the planner still skipped bytes nobody had looked at:
# - a file with the same head, size and modified time as a fully read one was skipped as "the
#   same file under a new name";
# - a file at the same path with the same head and a larger size was read from the old offset
#   as "the same file, grown".
# Both are right for the same file and lose events for another file that only looks like it.
# For this kind each of them must now prove the skipped bytes by their content check, read from
# the file itself; without proof the file is read from its start and the event key drops what
# is already stored. The WMS log keeps both shortcuts as they are.
async def _checkpoint_row(src, path: str):
    async with async_session() as s:
        return (await s.execute(text(
            "SELECT last_size, last_mtime, last_offset, consumed_checksum "
            "FROM log_ssh_file_checkpoints WHERE source_id = :id AND remote_path = :p"),
            {"id": src.id, "p": path})).one()


async def test_a_file_with_the_same_head_size_and_time_but_other_events_is_not_skipped(
        telemetry_source, monkeypatch, tmp_path):
    src = telemetry_source
    monkeypatch.setattr(settings, "ssh_fingerprint_bytes", len(S))
    files = {ACTIVE: (S + A + B, 1000.0)}
    _patch_sftp(monkeypatch, files)
    await _poll(src)                                              # read whole: size 30

    look_alike = S + X + Y                                        # same head, size and time
    files.clear()
    files.update({ROTATED: (look_alike, 1000.0), ACTIVE: (D, 1002.0)})
    stats = await _poll(src)

    assert [data for _, _, data in await _ranges(tmp_path, ROTATED)] == [look_alike]
    assert stats["content_skipped"] == 0


async def test_the_same_file_under_a_new_name_is_still_not_read_again(
        telemetry_source, monkeypatch, tmp_path):
    src = telemetry_source
    monkeypatch.setattr(settings, "ssh_fingerprint_bytes", len(S))
    files = {ACTIVE: (S + A + B, 1000.0)}
    _patch_sftp(monkeypatch, files)
    await _poll(src)

    files.clear()
    files.update({ROTATED: (S + A + B, 1000.0), ACTIVE: (D, 1002.0)})   # a plain rename
    await _poll(src)

    assert await _ranges(tmp_path, ROTATED) == [], "proven to be the same bytes: nothing to read"
    size, _mtime, offset, check = await _checkpoint_row(src, ROTATED)
    assert (size, offset) == (30, 30) and check is not None
    again = await _poll(src)
    assert again["files_fetched"] == 0


async def test_a_larger_file_at_the_same_path_with_the_same_head_is_not_read_from_the_old_offset(
        telemetry_source, monkeypatch, tmp_path):
    src = telemetry_source
    monkeypatch.setattr(settings, "ssh_fingerprint_bytes", len(S))
    files = {ACTIVE: (S + A + B, 1000.0)}
    _patch_sftp(monkeypatch, files)
    await _poll(src)                                              # read to offset 30

    replacement = S + X + Y + C                                   # same head, larger, other events
    files[ACTIVE] = (replacement, 1001.0)
    await _poll(src)

    assert [data for _, _, data in await _ranges(tmp_path)] == [S + A + B, replacement], \
        "X and Y lie before the old offset and must not be skipped"
    assert await _offset(src, ACTIVE) == len(replacement)


async def test_a_file_that_really_only_grew_is_still_read_from_the_old_offset(
        telemetry_source, monkeypatch, tmp_path):
    src = telemetry_source
    monkeypatch.setattr(settings, "ssh_fingerprint_bytes", len(S))
    files = {ACTIVE: (S + A + B, 1000.0)}
    _patch_sftp(monkeypatch, files)
    await _poll(src)

    files[ACTIVE] = (S + A + B + C, 1001.0)
    await _poll(src)

    assert [data for _, _, data in await _ranges(tmp_path)] == [S + A + B, C]


async def test_an_append_whose_earlier_bytes_cannot_be_proven_is_read_from_the_start(
        telemetry_source, monkeypatch, tmp_path):
    """A checkpoint from before the content check existed: no proof, so a safe re-read, once."""
    src = telemetry_source
    files = {ACTIVE: (A + B, 1000.0)}
    _patch_sftp(monkeypatch, files)
    await _poll(src)
    async with async_session() as s:
        await s.execute(text("UPDATE log_ssh_file_checkpoints SET consumed_checksum = NULL "
                             "WHERE source_id = :id"), {"id": src.id})
        await s.commit()

    files[ACTIVE] = (A + B + C, 1001.0)
    await _poll(src)
    files[ACTIVE] = (A + B + C + D, 1002.0)
    await _poll(src)

    assert [data for _, _, data in await _ranges(tmp_path)] == [A + B, A + B + C, D], \
        "one full re-read, and from then on only the new tail"


async def test_seeding_stores_a_content_check_for_a_large_rotated_copy_too(
        telemetry_source, monkeypatch, tmp_path):
    """Otherwise its next rename could not be proven and "start from now" would import it."""
    src = telemetry_source
    monkeypatch.setattr(settings, "ssh_fingerprint_bytes", len(S))
    second = "C:/logs/Telemetry/TelemetryLog.txt.2"
    files = {ROTATED: (S + A + B, 900.0)}
    _patch_sftp(monkeypatch, files)
    await _poll(src, LogSshFetchMode.seed)
    assert (await _checkpoint_row(src, ROTATED))[3] is not None

    files.clear()
    files.update({second: (S + A + B, 900.0)})                    # the cascade moves .1 to .2
    await _poll(src)

    assert await _ranges(tmp_path) == [], "seeded history must stay out after a rename"


async def test_a_wms_source_keeps_both_shortcuts_exactly_as_they_were(
        wms_source, monkeypatch, tmp_path):
    """Pinned on purpose, including what they get wrong: WMS behaviour does not change here."""
    src = wms_source
    monkeypatch.setattr(settings, "ssh_fingerprint_bytes", len(S))
    files = {ACTIVE: (S + A + B, 1000.0)}
    _patch_sftp(monkeypatch, files)
    await _poll(src)

    files.clear()
    files.update({ROTATED: (S + X + Y, 1000.0), ACTIVE: (S + A + B + C, 1001.0)})
    stats = await _poll(src)

    assert stats["content_skipped"] == 1, "same head, size and time: skipped as a rename"
    assert await _ranges(tmp_path, ROTATED) == []
    assert [data for _, _, data in await _ranges(tmp_path, ACTIVE)] == [S + A + B, C]
    assert (await _checkpoint_row(src, ACTIVE))[3] is None, "no content check for the WMS log"
