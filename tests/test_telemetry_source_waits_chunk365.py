"""Chunk 365: a telemetry source waits for a folder or a file that is not there yet.

Not every WMS machine has the handheld telemetry folder, and one that will have it may not have
it today. A telemetry source row for such a machine must not count as a failing server: after
ten failed polls a source is switched off, and it would then never pick the file up when it
appears.

- The SSH library answers "No matches found" alike for a folder that is missing, a folder with
  no matching file, and a folder it may not read. So that answer is never taken as absence by
  itself: the fetcher asks the server again (stat, then a listing) and only a folder that is
  truly missing, or truly holds no matching file, is "waiting".
- Waiting is visible (status "waiting" with its reason), is not a failure, and ends by itself
  on the first poll that finds a file.
- A folder that cannot be read, and any connection problem, is still a failure.
- The WMS server log keeps its behaviour: nothing matched is a failure, as it always was.
  Only its wording is clearer: the error says whether the folder is missing or holds no file.
- The hint is kept on the row: a connection test stores it too, a row with auto-poll off still
  shows it, and it goes when the folder or pattern of the row is changed.
"""

import uuid
from contextlib import asynccontextmanager

import asyncssh
import pytest
from sqlalchemy import delete, select

from app.settings import settings
from app.api.v1 import log_sources as sources_api  # not by name: pytest would collect test_*
from app.api.v1.log_sources import SshSourceUpdate, _status, _to_out, update_ssh_source
from app.config.database import async_session
from app.persistence.models.log_source_object import LogSourceObject
from app.persistence.models.log_ssh_fetch_run import LogSshFetchMode
from app.persistence.models.log_ssh_source import LogSshSource
from app.persistence.repositories.log_ssh_source_repository import LogSshSourceRepository
from app.services.mnp_log_ingestion.remote import remote_fetcher, ssh_client
from app.services.source_ingestion import log_formats

from tests.test_ssh_hardening_chunk2 import _FakeAttrs, _FakeSftp

CC = "TEST_CHUNK365_WAITS"
FOLDER = "C:/logs/Telemetry"
ACTIVE = f"{FOLDER}/TelemetryLog.txt"


class _Name:
    def __init__(self, filename: str):
        self.filename = filename


class _ServerLikeTheRealOne(_FakeSftp):
    """An SFTP server whose glob answers as the SSH library does: one error for three causes.

    `folder` is "missing", "readable" or "denied". `files` is {path: (bytes, mtime)}.
    """

    def __init__(self, files, folder: str):
        super().__init__(files)
        self.folder = folder

    async def glob(self, pattern):
        if self.folder != "readable" or not self.files:
            raise asyncssh.SFTPNoSuchFile("No matches found")
        return list(self.files.keys())

    async def stat(self, path):
        if path == FOLDER:
            if self.folder == "missing":
                raise asyncssh.SFTPNoSuchFile("No such file")
            return _FakeAttrs(None, 0.0)
        return await super().stat(path)

    async def readdir(self, path):
        if self.folder == "denied":
            raise asyncssh.SFTPPermissionDenied("Permission denied")
        return [_Name("."), _Name("..")] + [_Name(p.rsplit("/", 1)[1]) for p in self.files]


def _serve(monkeypatch, files, folder: str) -> None:
    @asynccontextmanager
    async def fake_sftp(source):
        yield _ServerLikeTheRealOne(files, folder), "SHA256:fakefingerprint"
    monkeypatch.setattr(remote_fetcher.ssh_client, "sftp", fake_sftp)


async def _cleanup() -> None:
    async with async_session() as s:
        await s.execute(delete(LogSourceObject).where(LogSourceObject.customer_code == CC))
        await s.execute(delete(LogSshSource).where(LogSshSource.customer_code == CC))
        await s.commit()


async def _add_source(log_format: str) -> uuid.UUID:
    src = LogSshSource(
        customer_code=CC, name="wms-1-handhelds", host=f"h-{uuid.uuid4().hex[:6]}.example",
        username="svc", remote_log_dir=FOLDER, file_glob="TelemetryLog.txt*",
        log_format=log_format, enabled=True)
    async with async_session() as s:
        s.add(src)
        await s.commit()
        return src.id


@pytest.fixture
async def telemetry_row(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "handheld_telemetry_sources_enabled", True)
    monkeypatch.setattr(settings, "log_parse_worker_enabled", True)
    monkeypatch.setattr(settings, "upload_dir", tmp_path)
    await _cleanup()
    yield await _add_source(log_formats.HANDHELD_TELEMETRY)
    await _cleanup()


@pytest.fixture
async def wms_row(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "log_parse_worker_enabled", True)
    monkeypatch.setattr(settings, "upload_dir", tmp_path)
    await _cleanup()
    yield await _add_source(log_formats.WMS_SERVER_LOG)
    await _cleanup()


async def _poll() -> dict:
    """One tick of the poller for the data space."""
    async with async_session() as s:
        return await remote_fetcher.fetch_now(
            s, CC, mode=LogSshFetchMode.incremental, enabled_only=True, skip_if_busy=True,
            drive_breaker=True)


async def _row(source_id) -> LogSshSource:
    async with async_session() as s:
        return await s.get(LogSshSource, source_id)


async def _queued() -> int:
    async with async_session() as s:
        return len((await s.execute(select(LogSourceObject.id).where(
            LogSourceObject.customer_code == CC))).all())


# =============================================================== which kind waits
def test_only_the_telemetry_kind_waits_for_its_files():
    assert log_formats.traits_of(log_formats.HANDHELD_TELEMETRY).waits_for_its_files is True
    assert log_formats.traits_of(log_formats.WMS_SERVER_LOG).waits_for_its_files is False


# =============================================================== waiting is not failing
async def test_a_telemetry_row_whose_folder_is_missing_waits_and_is_never_switched_off(
        telemetry_row, monkeypatch):
    _serve(monkeypatch, {}, folder="missing")

    for _ in range(settings.ssh_auto_disable_after_failures + 2):
        agg = await _poll()

    assert agg["errors"] == []
    assert [w["source"] for w in agg["waiting"]] == ["wms-1-handhelds"]
    row = await _row(telemetry_row)
    assert row.enabled is True and row.auto_disabled_at is None
    assert (row.consecutive_failures, row.last_error) == (0, None)
    assert "does not exist yet" in row.waiting_reason and FOLDER in row.waiting_reason
    assert _status(row) == "waiting"
    assert _to_out(row)["waiting_reason"] == row.waiting_reason


async def test_a_folder_that_holds_no_telemetry_file_yet_waits_too(telemetry_row, monkeypatch):
    _serve(monkeypatch, {}, folder="readable")

    agg = await _poll()

    row = await _row(telemetry_row)
    assert agg["errors"] == [] and _status(row) == "waiting"
    assert "no file" in row.waiting_reason and "TelemetryLog.txt*" in row.waiting_reason


async def test_polling_starts_by_itself_when_the_file_appears(
        telemetry_row, monkeypatch):
    files: dict = {}
    _serve(monkeypatch, files, folder="missing")
    await _poll()
    assert await _queued() == 0 and _status(await _row(telemetry_row)) == "waiting"

    files[ACTIVE] = (b'{"seq":1}\n{"seq":2}\n', 1000.0)      # the handheld update arrived
    _serve(monkeypatch, files, folder="readable")
    agg = await _poll()

    assert agg["errors"] == [] and agg.get("waiting", []) == []
    assert agg["objects_queued"] == 1 and await _queued() == 1
    row = await _row(telemetry_row)
    assert row.waiting_reason is None and row.last_ok_at is not None
    assert _status(row) == "live"


# =============================================================== a real problem still fails
async def test_a_folder_the_account_may_not_read_is_a_failure_not_a_wait(
        telemetry_row, monkeypatch):
    _serve(monkeypatch, {ACTIVE: (b'{"seq":1}\n', 1000.0)}, folder="denied")

    agg = await _poll()

    assert agg.get("waiting", []) == []
    assert "Permission denied" in agg["errors"][0]["error"]
    row = await _row(telemetry_row)
    assert row.consecutive_failures == 1 and row.waiting_reason is None
    assert _status(row) == "degraded"


async def test_a_server_that_cannot_be_reached_is_a_failure_and_ends_the_wait(
        telemetry_row, monkeypatch):
    _serve(monkeypatch, {}, folder="missing")
    await _poll()
    assert _status(await _row(telemetry_row)) == "waiting"

    @asynccontextmanager
    async def unreachable(source):
        raise ssh_client.SshConnectionError("Could not connect: timed out")
        yield  # pragma: no cover
    monkeypatch.setattr(remote_fetcher.ssh_client, "sftp", unreachable)
    agg = await _poll()

    assert "timed out" in agg["errors"][0]["error"]
    row = await _row(telemetry_row)
    assert row.consecutive_failures == 1 and row.waiting_reason is None
    assert _status(row) == "degraded"


async def test_files_that_are_listed_but_do_not_match_through_glob_are_a_failure(
        telemetry_row, monkeypatch):
    """The folder lists a telemetry file, yet glob found none: something is wrong, not absent."""
    class _GlobSeesNothing(_ServerLikeTheRealOne):
        async def glob(self, pattern):
            raise asyncssh.SFTPNoSuchFile("No matches found")

    @asynccontextmanager
    async def fake_sftp(source):
        yield _GlobSeesNothing({ACTIVE: (b'{"seq":1}\n', 1000.0)}, "readable"), "SHA256:fp"
    monkeypatch.setattr(remote_fetcher.ssh_client, "sftp", fake_sftp)

    agg = await _poll()

    assert agg.get("waiting", []) == [] and len(agg["errors"]) == 1
    assert (await _row(telemetry_row)).consecutive_failures == 1


# =============================================================== the WMS log is as it was
@pytest.mark.parametrize("folder, files, says", [
    ("missing", {}, f"the folder {FOLDER!r} does not exist"),
    ("readable", {}, f"no file in {FOLDER!r} matches 'TelemetryLog.txt*'"),
    ("denied", {ACTIVE: (b"line\n", 1000.0)}, "Permission denied"),
])
async def test_a_wms_row_with_nothing_to_match_still_fails_and_says_which_it_is(
        wms_row, monkeypatch, folder, files, says):
    _serve(monkeypatch, files, folder=folder)

    agg = await _poll()

    assert agg.get("waiting", []) == []
    assert says in agg["errors"][0]["error"] and "yet" not in agg["errors"][0]["error"]
    row = await _row(wms_row)
    assert row.consecutive_failures == 1 and row.waiting_reason is None
    assert says in row.last_error and _status(row) == "degraded"


async def test_a_wms_row_is_still_switched_off_after_ten_polls_of_a_missing_folder(
        wms_row, monkeypatch):
    _serve(monkeypatch, {}, folder="missing")

    for _ in range(settings.ssh_auto_disable_after_failures):
        await _poll()

    row = await _row(wms_row)
    assert row.enabled is False and row.auto_disabled_at is not None


# =============================================================== the test button
async def test_the_test_button_says_a_telemetry_folder_is_not_there_yet(
        telemetry_row, monkeypatch):
    @asynccontextmanager
    async def fake_sftp(source):
        yield _ServerLikeTheRealOne({}, "missing"), "SHA256:fakefingerprint"
    monkeypatch.setattr(ssh_client, "sftp", fake_sftp)

    result = await ssh_client.test_connection(await _row(telemetry_row))

    assert result["matched_files"] == 0 and result["sample"] == []
    assert result["fingerprint"] == "SHA256:fakefingerprint"
    assert "does not exist yet" in result["waiting"]


async def test_the_test_button_still_fails_for_a_wms_row_with_nothing_to_match(
        wms_row, monkeypatch):
    @asynccontextmanager
    async def fake_sftp(source):
        yield _ServerLikeTheRealOne({}, "missing"), "SHA256:fakefingerprint"
    monkeypatch.setattr(ssh_client, "sftp", fake_sftp)

    with pytest.raises(ssh_client.SshConnectionError, match="does not exist") as refused:
        await ssh_client.test_connection(await _row(wms_row))
    assert FOLDER in str(refused.value) and "yet" not in str(refused.value)


# =============================================================== the hint stays on the row
async def _press_test(source_id) -> dict:
    async with async_session() as s:
        return await sources_api.test_ssh_source(
            source_id, customer=CC, repo=LogSshSourceRepository(s))


async def test_a_test_of_a_row_with_auto_poll_off_leaves_its_hint_on_the_row(
        telemetry_row, monkeypatch):
    async with async_session() as s:
        row = await s.get(LogSshSource, telemetry_row)
        row.enabled = False
        await s.commit()

    @asynccontextmanager
    async def nothing_there(source):
        yield _ServerLikeTheRealOne({}, "missing"), "SHA256:fakefingerprint"
    monkeypatch.setattr(ssh_client, "sftp", nothing_there)
    assert "does not exist yet" in (await _press_test(telemetry_row))["waiting"]

    out = _to_out(await _row(telemetry_row))
    assert out["status"] == "disabled", "the row is off, and that is still what it says"
    assert "does not exist yet" in out["waiting_reason"], "but the hint is there to read"

    @asynccontextmanager
    async def file_arrived(source):
        yield (_ServerLikeTheRealOne({ACTIVE: (b'{"seq":1}\n', 1000.0)}, "readable"),
               "SHA256:fakefingerprint")
    monkeypatch.setattr(ssh_client, "sftp", file_arrived)
    assert (await _press_test(telemetry_row))["matched_files"] == 1
    assert (await _row(telemetry_row)).waiting_reason is None, "a test that finds a file ends it"


async def test_changing_the_folder_of_a_row_drops_the_hint_about_the_old_one(
        telemetry_row, monkeypatch):
    _serve(monkeypatch, {}, folder="missing")
    await _poll()
    assert (await _row(telemetry_row)).waiting_reason

    async with async_session() as s:
        out = await update_ssh_source(
            telemetry_row, SshSourceUpdate(remote_log_dir="C:/logs/Telemetry2"),
            customer=CC, repo=LogSshSourceRepository(s))

    assert out["waiting_reason"] is None


# =============================================================== a file that cannot be read
class _OneFileDenied(_ServerLikeTheRealOne):
    """The listing finds the file, and asking about it is refused."""

    def __init__(self, files, error):
        super().__init__(files, "readable")
        self.error = error

    async def stat(self, path):
        if path in self.files:
            raise self.error
        return await super().stat(path)


def _serve_with(monkeypatch, server) -> None:
    @asynccontextmanager
    async def fake_sftp(source):
        yield server, "SHA256:fakefingerprint"
    monkeypatch.setattr(remote_fetcher.ssh_client, "sftp", fake_sftp)


async def test_a_telemetry_file_the_account_may_not_read_is_a_failure_not_a_quiet_success(
        telemetry_row, monkeypatch):
    _serve_with(monkeypatch, _OneFileDenied(
        {ACTIVE: (b'{"seq":1}\n', 1000.0)}, asyncssh.SFTPPermissionDenied("Permission denied")))

    agg = await _poll()

    assert agg["by_source"] == [], "a poll that read nothing it was refused is not a success"
    assert "Permission denied" in agg["errors"][0]["error"]
    row = await _row(telemetry_row)
    assert row.consecutive_failures == 1 and row.last_ok_at is None
    assert _status(row) == "degraded"


async def test_a_telemetry_file_that_vanished_between_listing_and_reading_is_still_skipped(
        telemetry_row, monkeypatch):
    """A rotation in progress: the listed name is gone a moment later. Not a failure."""
    _serve_with(monkeypatch, _OneFileDenied(
        {ACTIVE: (b'{"seq":1}\n', 1000.0)}, asyncssh.SFTPNoSuchFile("No such file")))

    agg = await _poll()

    assert agg["errors"] == [] and (await _row(telemetry_row)).consecutive_failures == 0


async def test_a_wms_file_the_server_refuses_fails_the_poll_too(wms_row, monkeypatch):
    """One rule for every kind (the owner's decision): a refused file is never passed over.

    A WMS file that could be listed but not opened always failed the poll; one whose size and
    time were refused was skipped without a word. Now both fail.
    """
    _serve_with(monkeypatch, _OneFileDenied(
        {ACTIVE: (b"line\n", 1000.0)}, asyncssh.SFTPPermissionDenied("Permission denied")))

    agg = await _poll()

    assert agg["by_source"] == [] and "Permission denied" in agg["errors"][0]["error"]
    row = await _row(wms_row)
    assert row.consecutive_failures == 1 and _status(row) == "degraded"


async def test_a_wms_file_that_vanished_between_listing_and_reading_is_still_skipped(
        wms_row, monkeypatch):
    _serve_with(monkeypatch, _OneFileDenied(
        {ACTIVE: (b"line\n", 1000.0)}, asyncssh.SFTPNoSuchFile("No such file")))

    agg = await _poll()

    assert agg["errors"] == [] and (await _row(wms_row)).consecutive_failures == 0


def test_no_kind_of_log_may_pass_over_a_refused_file():
    assert not hasattr(log_formats.LogFormatTraits(), "fails_on_unreadable_file"), \
        "it is the rule for every kind now, not a choice per kind"


# =============================================================== "from now" survives the wait
async def _start_from_now(source_id) -> dict:
    """What the dialog runs for "from now": a seed fetch of that one source."""
    async with async_session() as s:
        return await remote_fetcher.fetch_now(
            s, CC, source_id=source_id, mode=LogSshFetchMode.seed)


async def test_from_now_chosen_while_the_folder_is_missing_still_means_no_backfill(
        telemetry_row, monkeypatch, tmp_path):
    files: dict = {}
    _serve(monkeypatch, files, folder="missing")

    agg = await _start_from_now(telemetry_row)

    assert [w["source"] for w in agg["waiting"]] == ["wms-1-handhelds"]
    assert (await _row(telemetry_row)).pending_start_mode == "seed", \
        "nothing could be marked as read, so the choice is kept for the first file"
    assert _to_out(await _row(telemetry_row))["pending_start_mode"] == "seed"

    old = b'{"seq":1}\n{"seq":2}\n'
    files[ACTIVE] = (old, 1000.0)                 # a file that already holds older events
    _serve(monkeypatch, files, folder="readable")
    agg = await _poll()

    assert agg["errors"] == [] and agg["objects_queued"] == 0 and await _queued() == 0, \
        "the first poll that sees the file marks it as read; it does not read from byte zero"
    row = await _row(telemetry_row)
    assert row.pending_start_mode is None and row.waiting_reason is None

    files[ACTIVE] = (old + b'{"seq":3}\n', 1001.0)
    agg = await _poll()
    assert agg["objects_queued"] == 1
    async with async_session() as s:
        obj = (await s.execute(select(LogSourceObject).where(
            LogSourceObject.customer_code == CC))).scalar_one()
    assert (tmp_path / obj.storage_key).read_bytes() == b'{"seq":3}\n', "only what came after"


async def test_a_row_that_waits_without_from_now_reads_the_file_from_its_start(
        telemetry_row, monkeypatch):
    files: dict = {}
    _serve(monkeypatch, files, folder="missing")
    await _poll()
    assert (await _row(telemetry_row)).pending_start_mode is None

    files[ACTIVE] = (b'{"seq":1}\n{"seq":2}\n', 1000.0)
    _serve(monkeypatch, files, folder="readable")

    assert (await _poll())["objects_queued"] == 1, "nobody asked to skip the history"


# =============================================================== the test cannot hang
async def test_a_listing_that_never_answers_ends_the_test_with_a_timeout(
        telemetry_row, monkeypatch):
    import asyncio

    class _Hangs(_ServerLikeTheRealOne):
        async def glob(self, pattern):
            await asyncio.sleep(30)

    @asynccontextmanager
    async def fake_sftp(source):
        yield _Hangs({}, "readable"), "SHA256:fakefingerprint"
    monkeypatch.setattr(ssh_client, "sftp", fake_sftp)
    monkeypatch.setattr(settings, "ssh_operation_timeout_seconds", 0.05)

    with pytest.raises(ssh_client.SshConnectionError, match="exceeded"):
        await asyncio.wait_for(
            ssh_client.test_connection(await _row(telemetry_row)), timeout=5)


async def test_the_test_route_is_bounded_end_to_end_and_says_it_timed_out(
        telemetry_row, monkeypatch):
    import asyncio
    from fastapi import HTTPException

    @asynccontextmanager
    async def never_connects(source):
        await asyncio.sleep(30)
        yield  # pragma: no cover
    monkeypatch.setattr(ssh_client, "sftp", never_connects)
    monkeypatch.setattr(settings, "ssh_test_timeout_seconds", 0.05)

    with pytest.raises(HTTPException) as refused:
        await asyncio.wait_for(_press_test(telemetry_row), timeout=5)

    assert refused.value.status_code == 502 and "timed out" in refused.value.detail


# =============================================================== waiting does not stay fresh
async def test_a_waiting_status_ages_into_stale_when_polling_has_stopped(telemetry_row):
    from datetime import datetime, timedelta, timezone

    async with async_session() as s:
        row = await s.get(LogSshSource, telemetry_row)
        row.waiting_reason = "the folder 'C:/logs/Telemetry' does not exist yet"
        row.last_attempt_at = datetime.now(timezone.utc)
        await s.commit()
    assert _status(await _row(telemetry_row)) == "waiting"

    async with async_session() as s:
        row = await s.get(LogSshSource, telemetry_row)
        row.last_attempt_at = datetime.now(timezone.utc) - timedelta(hours=1)
        await s.commit()
    assert _status(await _row(telemetry_row)) == "stale", \
        "nobody has looked for an hour on a one-minute cadence: 'waiting' would be a guess"


# =============================================================== the start choice is never lost
async def _poll_reads_only_what_comes_after(source_id, files, monkeypatch, tmp_path) -> None:
    """The first poll that can read the old file fetches nothing; the next fetches the new line."""
    agg = await _poll()
    assert agg["errors"] == [] and agg["objects_queued"] == 0 and await _queued() == 0, \
        "the start that was chosen is applied; the file is not read from byte zero"
    assert (await _row(source_id)).pending_start_mode is None

    data, mtime = files[ACTIVE]
    new_line = b'{"seq":9}\n' if data.startswith(b"{") else b"a new line\n"
    files[ACTIVE] = (data + new_line, mtime + 1)
    assert (await _poll())["objects_queued"] == 1
    async with async_session() as s:
        obj = (await s.execute(select(LogSourceObject).where(
            LogSourceObject.customer_code == CC))).scalar_one()
    assert (tmp_path / obj.storage_key).read_bytes() == new_line


async def test_from_now_that_failed_on_a_refused_file_is_kept_and_applied_once_it_can_be(
        telemetry_row, monkeypatch, tmp_path):
    files = {ACTIVE: (b'{"seq":1}\n{"seq":2}\n', 1000.0)}
    _serve_with(monkeypatch, _OneFileDenied(
        files, asyncssh.SFTPPermissionDenied("Permission denied")))

    agg = await _start_from_now(telemetry_row)

    assert "Permission denied" in agg["errors"][0]["error"]
    assert (await _row(telemetry_row)).pending_start_mode == "seed", \
        "setup did not apply the start, so it is saved: enabling the row must not backfill"

    _serve(monkeypatch, files, folder="readable")          # the permission was repaired
    await _poll_reads_only_what_comes_after(telemetry_row, files, monkeypatch, tmp_path)


async def test_from_now_on_a_wms_server_that_could_not_be_reached_is_kept_too(
        wms_row, monkeypatch, tmp_path):
    @asynccontextmanager
    async def unreachable(source):
        raise ssh_client.SshConnectionError("Could not connect: timed out")
        yield  # pragma: no cover
    monkeypatch.setattr(remote_fetcher.ssh_client, "sftp", unreachable)

    agg = await _start_from_now(wms_row)

    assert "timed out" in agg["errors"][0]["error"]
    assert (await _row(wms_row)).pending_start_mode == "seed"

    files = {ACTIVE: (b"an old line\nanother old line\n", 1000.0)}
    _serve(monkeypatch, files, folder="readable")
    await _poll_reads_only_what_comes_after(wms_row, files, monkeypatch, tmp_path)


async def test_a_kept_start_is_not_dropped_by_a_poll_whose_file_vanished(
        telemetry_row, monkeypatch, tmp_path):
    _serve(monkeypatch, {}, folder="missing")
    await _start_from_now(telemetry_row)

    files = {ACTIVE: (b'{"seq":1}\n{"seq":2}\n', 1000.0)}
    rotating = _ServerLikeTheRealOne(dict(files), "readable")
    rotating.before_open = lambda path: rotating.files.pop(path, None)   # gone before the read
    _serve_with(monkeypatch, rotating)
    agg = await _poll()

    assert agg["errors"] == [] and agg["vanished"] == 1
    assert (await _row(telemetry_row)).pending_start_mode == "seed", \
        "nothing was marked as read, so the choice has not been applied yet"

    _serve(monkeypatch, files, folder="readable")
    await _poll_reads_only_what_comes_after(telemetry_row, files, monkeypatch, tmp_path)


async def test_choosing_all_history_replaces_a_kept_from_now(telemetry_row, monkeypatch):
    _serve(monkeypatch, {}, folder="missing")
    await _start_from_now(telemetry_row)
    assert (await _row(telemetry_row)).pending_start_mode == "seed"

    async with async_session() as s:        # a plain enable keeps it: it is a resume
        out = await update_ssh_source(telemetry_row, SshSourceUpdate(enabled=True),
                                      customer=CC, repo=LogSshSourceRepository(s))
    assert out["pending_start_mode"] == "seed"

    async with async_session() as s:        # "all existing history" says so, and replaces it
        out = await update_ssh_source(
            telemetry_row, SshSourceUpdate(enabled=True, pending_start_mode=None),
            customer=CC, repo=LogSshSourceRepository(s))
    assert out["pending_start_mode"] is None and out["pending_start_from"] is None

    files = {ACTIVE: (b'{"seq":1}\n{"seq":2}\n', 1000.0)}
    _serve(monkeypatch, files, folder="readable")
    assert (await _poll())["objects_queued"] == 1, "the history is read, as chosen"


def test_a_start_cannot_be_set_through_an_update_only_removed():
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        SshSourceUpdate(pending_start_mode="seed")
