"""Chunk 361: every SSH source and every queued byte range carries a log kind (`log_format`).

Until now the pipeline could read exactly one kind of log: the parse worker always ran the WMS
server-log parser. This chunk adds the kind and the one switch that reads it, and registers ONLY
the WMS kind, so nothing a server-log range does may change:

- a source and a queue row get `m3_dotnet` by themselves (the database default), so rows queued
  by the code that ran before the deploy still drain;
- the fetcher copies the source's kind onto each queue row it writes;
- the parse worker asks `ingestor_for(kind)`; an unknown kind is abandoned at the first attempt,
  because no retry can teach the worker a format it does not have;
- the queue path and the direct Stage 1 call store the same entries for the same bytes;
- the API returns the kind, refuses a kind nobody registered, and refuses to change it on a
  source that exists (its checkpoints describe bytes read as the old kind).
"""

import uuid

import pytest
from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import delete, select, text

from app.settings import settings
from app.config.database import async_session
from app.api.v1.log_sources import (
    SshSourceCreate, SshSourceUpdate, create_ssh_source, update_ssh_source,
)
from app.persistence.models.job import Job
from app.persistence.models.log_entry import LogEntry
from app.persistence.models.log_source_object import LogSourceObject, SourceObjectStatus
from app.persistence.models.log_ssh_fetch_run import LogSshFetchMode
from app.persistence.models.log_ssh_source import LogSshSource
from app.persistence.repositories.log_ssh_source_repository import LogSshSourceRepository
from app.persistence.storage.local import LocalStorage
from app.services.mnp_log_ingestion.LogIngestion import DOCUMENT_TYPE
from app.services.mnp_log_ingestion.pipeline.parse_insert import run_log_parse_insert
from app.services.mnp_log_ingestion.remote import remote_fetcher
from app.services.source_ingestion import ingestors
from app.services.source_ingestion.wms_server_log import WmsServerLogIngestor
from app.services.workers import log_parse_worker as lpw

from tests.test_ingest_queue_chunk17 import CC, _cleanup, _get, _mk_row, clean  # noqa: F401
from tests.test_ssh_hardening_chunk2 import _patch_sftp

OTHER = "TEST_CHUNK361"

_LINES = (
    "2026-08-05 12:00:00,000 (BENCHUSER) [1] DEBUG "
    "Server.CommonCode.ApiLogHandler MoveNext - REQUEST: http://x/api/test\n"
    "2026-08-05 12:00:00,250 (BENCHUSER) [1] DEBUG "
    "Server.CommonCode.ApiLogHandler MoveNext - RESPONSE: {\"ok\":true}\n"
    "2026-08-05 12:00:01,000 (BENCHUSER) [2] INFO  "
    "Server.Managers.ItemManager GetItem - Downloaded 1 Records\n"
)


def _store(tmp_path, customer_code: str, data: bytes) -> str:
    key = f"{customer_code}/{uuid.uuid4().hex}/app.log"
    path = tmp_path / key
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return key


async def _entries(customer_code: str) -> list[tuple]:
    async with async_session() as s:
        rows = (await s.execute(
            select(LogEntry.entry_hash, LogEntry.timestamp, LogEntry.entry_type, LogEntry.level,
                   LogEntry.user_ctx, LogEntry.logger, LogEntry.method, LogEntry.message,
                   LogEntry.raw_body, LogEntry.line_number)
            .where(LogEntry.customer_code == customer_code)
            .order_by(LogEntry.line_number))).all()
    return [tuple(r) for r in rows]


# =============================================================== the registry
def test_the_wms_kind_is_the_default_and_the_only_one_a_source_can_be_created_with():
    assert ingestors.WMS_SERVER_LOG == "m3_dotnet"
    assert ingestors.creatable_log_formats() == ("m3_dotnet",)
    assert isinstance(ingestors.ingestor_for("m3_dotnet"), WmsServerLogIngestor)


def test_an_unknown_kind_is_refused_by_name():
    with pytest.raises(ingestors.UnknownLogFormat) as err:
        ingestors.ingestor_for("printer_log")
    assert "printer_log" in str(err.value)
    # ValueError is what the shared retry policy treats as "retrying cannot help"
    assert isinstance(err.value, ValueError)


# =============================================================== defaults in the database
async def test_a_queue_row_written_without_a_kind_is_a_wms_row(clean):
    """The code that ran before the deploy never names the column: the database fills it in."""
    row_id = uuid.uuid4()
    async with async_session() as s:
        await s.execute(text(
            "INSERT INTO log_source_objects (id, customer_code, source_name, remote_path, "
            "start_offset, end_offset, storage_key, created_at) "
            "VALUES (:id, :cc, 'src-a', 'C:/logs/app.log', 0, 10, :key, now())"),
            {"id": row_id, "cc": CC, "key": f"{CC}/{row_id.hex}/app.log"})
        await s.commit()
    assert (await _get(row_id)).log_format == "m3_dotnet"


async def test_a_source_written_without_a_kind_is_a_wms_source():
    source_id = uuid.uuid4()
    try:
        async with async_session() as s:
            await s.execute(text(
                "INSERT INTO log_ssh_sources (id, customer_code, name, host, port, username, "
                "remote_log_dir, file_glob, enabled, created_at, updated_at) "
                "VALUES (:id, :cc, 'old-row', 'h.example', 22, 'svc', 'C:/logs', '*.log', false, "
                "now(), now())"), {"id": source_id, "cc": OTHER})
            await s.commit()
            kind = await s.scalar(select(LogSshSource.log_format).where(LogSshSource.id == source_id))
        assert kind == "m3_dotnet"
    finally:
        async with async_session() as s:
            await s.execute(delete(LogSshSource).where(LogSshSource.customer_code == OTHER))
            await s.commit()


# =============================================================== the fetcher copies the kind
async def test_the_fetcher_copies_the_sources_kind_onto_the_queue_row(
        committed_source, monkeypatch, tmp_path, clean):
    monkeypatch.setattr(settings, "log_parse_worker_enabled", True)
    monkeypatch.setattr(settings, "upload_dir", tmp_path)
    src = committed_source
    assert src.log_format == "m3_dotnet"
    _patch_sftp(monkeypatch, {"C:/logs/app.log": (_LINES.encode(), 1000.0)})
    try:
        stats = await remote_fetcher._fetch_source(src, LogSshFetchMode.incremental, None)
        assert stats["objects_queued"] == 1
        async with async_session() as s:
            row = (await s.execute(select(LogSourceObject).where(
                LogSourceObject.customer_code == src.customer_code))).scalars().one()
        assert row.log_format == src.log_format
    finally:
        await _cleanup(src.customer_code)


# =============================================================== the switch in the parse worker
async def test_a_row_queued_before_the_deploy_still_drains(clean, tmp_path, monkeypatch):
    """A waiting row with only the database default goes through the WMS ingestor as before."""
    monkeypatch.setattr(settings, "upload_dir", tmp_path)
    key = _store(tmp_path, CC, _LINES.encode())
    row_id = uuid.uuid4()
    async with async_session() as s:
        await s.execute(text(
            "INSERT INTO log_source_objects (id, customer_code, source_name, remote_path, "
            "start_offset, end_offset, storage_key, created_at) "
            "VALUES (:id, :cc, 'src-a', 'C:/logs/app.log', 0, :end, :key, now())"),
            {"id": row_id, "cc": CC, "end": len(_LINES.encode()), "key": key})
        await s.commit()

    drained = await lpw.drain_once()

    assert drained["claimed"] == 1 and drained["ingested"] == 1
    row = await _get(row_id)
    assert row.status == SourceObjectStatus.ingested
    assert row.job_id is not None
    assert row.entries_inserted == 3


async def test_a_row_of_an_unknown_kind_is_abandoned_at_once_and_stores_nothing(
        clean, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "upload_dir", tmp_path)
    key = _store(tmp_path, CC, _LINES.encode())
    row_id = await _mk_row(storage_key=key)
    async with async_session() as s:
        await s.execute(text("UPDATE log_source_objects SET log_format = 'no_such_kind' "
                             "WHERE id = :id"), {"id": row_id})
        await s.commit()

    drained = await lpw.drain_once()

    assert drained == {"claimed": 1, "ingested": 0, "failed": 0, "abandoned": 1}
    row = await _get(row_id)
    assert row.status == SourceObjectStatus.abandoned
    assert row.attempts == 1
    assert "no_such_kind" in (row.last_error or "")
    assert await _entries(CC) == []
    assert (tmp_path / key).exists(), "the bytes of an abandoned range must stay for a re-arm"


async def test_one_unknown_kind_does_not_stop_the_wms_rows_behind_it(clean, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "upload_dir", tmp_path)
    bad = await _mk_row(storage_key=_store(tmp_path, CC, _LINES.encode()))
    async with async_session() as s:
        await s.execute(text("UPDATE log_source_objects SET log_format = 'no_such_kind' "
                             "WHERE id = :id"), {"id": bad})
        await s.commit()
    good = await _mk_row(storage_key=_store(tmp_path, CC, _LINES.encode()))

    drained = await lpw.drain_once()

    assert drained["abandoned"] == 1 and drained["ingested"] == 1
    assert (await _get(good)).status == SourceObjectStatus.ingested


# =============================================================== same bytes, same entries
async def test_the_queue_path_stores_what_the_direct_stage_1_call_stores(tmp_path, monkeypatch):
    """The no-regression guard: the WMS ingestor behind the switch and the unchanged Stage 1
    function called directly must write identical entries for the same bytes."""
    monkeypatch.setattr(settings, "upload_dir", tmp_path)
    monkeypatch.setattr(settings, "log_parse_delete_ingested_files", False)
    data = _LINES.encode()
    for cc in (CC, OTHER):
        await _cleanup(cc)
    try:
        # the queue path, as the worker runs it
        await _mk_row(CC, storage_key=_store(tmp_path, CC, data))
        assert (await lpw.drain_once())["ingested"] == 1

        # the direct call, as the inline fetch path and the upload endpoint run it
        key = _store(tmp_path, OTHER, data)
        async with async_session() as s:
            job = Job(customer_code=OTHER, filename="src-a/app.log", storage_key=key,
                      document_type=DOCUMENT_TYPE)
            s.add(job)
            await s.commit()
            job_id = job.id
        async with async_session() as s:
            assert await run_log_parse_insert(job_id, s, LocalStorage(tmp_path)) == 3

        through_queue, direct = await _entries(CC), await _entries(OTHER)
        assert len(through_queue) == 3
        assert through_queue == direct
    finally:
        for cc in (CC, OTHER):
            await _cleanup(cc)


# =============================================================== the API
async def _delete_sources(customer_code: str) -> None:
    async with async_session() as s:
        await s.execute(delete(LogSshSource).where(LogSshSource.customer_code == customer_code))
        await s.commit()


def _create_body(**extra) -> SshSourceCreate:
    return SshSourceCreate(name="wms-1", host="h.example", username="svc",
                           remote_log_dir="C:/logs", private_key_path="/keys/id", **extra)


async def test_a_new_source_is_a_wms_source_and_says_so():
    await _delete_sources(OTHER)
    try:
        async with async_session() as s:
            out = await create_ssh_source(_create_body(), customer=OTHER,
                                          repo=LogSshSourceRepository(s))
        assert out["log_format"] == "m3_dotnet"
    finally:
        await _delete_sources(OTHER)


async def test_a_kind_nobody_registered_is_refused_and_nothing_is_saved():
    await _delete_sources(OTHER)
    try:
        async with async_session() as s:
            with pytest.raises(HTTPException) as err:
                await create_ssh_source(_create_body(log_format="handheld_telemetry"),
                                        customer=OTHER, repo=LogSshSourceRepository(s))
        assert err.value.status_code == 422
        assert "handheld_telemetry" in str(err.value.detail)
        async with async_session() as s:
            assert await s.scalar(select(LogSshSource.id).where(
                LogSshSource.customer_code == OTHER)) is None
    finally:
        await _delete_sources(OTHER)


async def test_the_kind_of_an_existing_source_cannot_be_changed():
    await _delete_sources(OTHER)
    try:
        async with async_session() as s:
            repo = LogSshSourceRepository(s)
            out = await create_ssh_source(_create_body(), customer=OTHER, repo=repo)
            source_id = uuid.UUID(out["id"])
            with pytest.raises(HTTPException) as err:
                await update_ssh_source(source_id, SshSourceUpdate(log_format="another_kind"),
                                        customer=OTHER, repo=repo)
            assert err.value.status_code == 409
            # naming the kind it already has is not a change, and other fields still save
            same = await update_ssh_source(
                source_id, SshSourceUpdate(log_format="m3_dotnet", file_glob="*.txt*"),
                customer=OTHER, repo=repo)
        assert same["log_format"] == "m3_dotnet" and same["file_glob"] == "*.txt*"
    finally:
        await _delete_sources(OTHER)


def test_the_kind_has_a_length_the_column_can_hold():
    with pytest.raises(ValidationError):
        _create_body(log_format="x" * 33)
