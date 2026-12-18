"""Chunk 364: handheld telemetry is stored, and still cannot be switched on.

A queued range of the telemetry kind now goes through `HandheldTelemetryIngestor` into
`handheld_events`, `handheld_sessions`, `handheld_devices` and `source_rejected_lines`. No source
can be created with that kind yet, so on a server none of this runs.

What must hold, and is tested here against the real database through the parse worker:
- an event is one row per (customer, session, seq), however often and in whatever order its
  line is read, and the session and device rows end up identical too;
- a line that claims a stored identity with other content is kept for inspection and is not
  counted;
- a line the parser or the DATABASE refuses becomes a refused line, and the good lines around
  it are committed;
- an outage is not a refusal: the range fails, nothing is stored, and the queue retries it;
- a WMS range that holds telemetry is abandoned before anything reaches `log_entries`.
"""

import json
import uuid
from datetime import datetime, timezone

import pytest
from fastapi import HTTPException
from sqlalchemy import delete, func, select

from app.settings import settings
from app.config.database import async_session
from app.api.v1.log_sources import SshSourceCreate, create_ssh_source
from app.persistence.models.customer import Customer
from app.persistence.models.handheld_telemetry import (
    HandheldDevice, HandheldEvent, HandheldSession,
)
from app.persistence.models.job import Job
from app.persistence.models.log_entry import LogEntry
from app.persistence.models.log_regroup_pending import LogRegroupPending
from app.persistence.models.log_source_object import LogSourceObject, SourceObjectStatus
from app.persistence.models.log_ssh_fetch_run import LogSshFetchMode
from app.persistence.models.log_ssh_source import LogSshSource
from app.persistence.models.source_rejected_line import SourceRejectedLine
from app.persistence.repositories.log_ssh_source_repository import LogSshSourceRepository
from app.services.mnp_log_ingestion.remote import remote_fetcher
from app.services.source_ingestion import ingestors, log_formats
from app.services.source_ingestion.handheld_telemetry import parser, storage
from app.services.source_ingestion.handheld_telemetry.ingestor import HandheldTelemetryIngestor
from app.services.workers import log_parse_worker as lpw

from tests.test_ssh_hardening_chunk2 import _patch_sftp

CC = "TEST_CHUNK364"
SESSION_1, SESSION_2 = "sess-0001", "sess-0002"


def _event(seq: int, *, session: str = SESSION_1, event: str = "net.call", device: str = "DEV0001",
           number: int = 22, user: str = "JSMITH", warehouse: str = "AAA",
           ts: str | None = None, version: str = "0.1.72", **attrs) -> str:
    if event == "net.call" and not attrs:
        attrs = {"req_id": f"22-req-{seq}", "method": "GetToken", "http": "GET",
                 "path": "/api/server/GetToken", "status": 200, "ttfb_ms": 48, "total_ms": 49,
                 "resp_bytes": 129, "conn_reused": True,
                 "server_time": "2026-12-16 10:55:08.234"}
    return json.dumps({
        "ts": ts or f"2026-12-16T11:47:{seq:02d}.000Z", "level": "INFO", "event": event,
        "seq": seq, "session": session, "device_number": number, "device_name": device,
        "user": user, "warehouse": warehouse, "transaction": "Putaway", "app_version": version,
        "attrs": attrs})


def _app_start(seq: int, **more) -> str:
    return _event(seq, event="session.app_start", user="", warehouse="", number=0, sdk=34,
                  model="CK67", manufacturer="Honeywell", server="http://wms-test:80",
                  build="release", **more)


async def _cleanup() -> None:
    async with async_session() as s:
        for model in (HandheldEvent, HandheldSession, HandheldDevice, SourceRejectedLine,
                      LogSourceObject, LogEntry, LogRegroupPending, Job, LogSshSource):
            await s.execute(delete(model).where(model.customer_code == CC))
        await s.commit()


@pytest.fixture
async def clean(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "upload_dir", tmp_path)
    monkeypatch.setattr(settings, "log_parse_worker_enabled", True)
    await _cleanup()
    yield tmp_path
    await _cleanup()


async def _queue(tmp_path, lines: list[str], *, log_format: str = log_formats.HANDHELD_TELEMETRY,
                 text: str | None = None) -> uuid.UUID:
    """Commit one waiting range holding these lines, as the fetcher would have left it."""
    data = (text if text is not None else "\n".join(lines) + "\n").encode("utf-8")
    key = f"{CC}/{uuid.uuid4().hex}/TelemetryLog.txt"
    path = tmp_path / key
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    async with async_session() as s:
        row = LogSourceObject(customer_code=CC, source_name="src-handhelds", log_format=log_format,
                              remote_path="C:/logs/Telemetry/TelemetryLog.txt", start_offset=0,
                              end_offset=len(data), storage_key=key)
        s.add(row)
        await s.commit()
        return row.id


async def _drain() -> dict:
    return await lpw.drain_once()


async def _range(row_id: uuid.UUID) -> LogSourceObject:
    async with async_session() as s:
        return (await s.execute(select(LogSourceObject).where(LogSourceObject.id == row_id))
                ).scalars().one()


async def _events() -> list[HandheldEvent]:
    async with async_session() as s:
        return list((await s.execute(select(HandheldEvent).where(HandheldEvent.customer_code == CC)
                                     .order_by(HandheldEvent.session_id, HandheldEvent.seq))
                     ).scalars().all())


async def _rejected() -> list[SourceRejectedLine]:
    async with async_session() as s:
        return list((await s.execute(
            select(SourceRejectedLine).where(SourceRejectedLine.customer_code == CC)
            .order_by(SourceRejectedLine.line_number, SourceRejectedLine.reason))).scalars().all())


def _without(row, *skipped: str) -> dict:
    return {c.name: getattr(row, c.name) for c in row.__table__.columns if c.name not in skipped}


async def _summaries() -> tuple[list[dict], list[dict]]:
    """Session and device rows without the one column that says when they were recomputed."""
    async with async_session() as s:
        sessions = (await s.execute(select(HandheldSession).where(
            HandheldSession.customer_code == CC).order_by(HandheldSession.session_id))
        ).scalars().all()
        devices = (await s.execute(select(HandheldDevice).where(
            HandheldDevice.customer_code == CC).order_by(HandheldDevice.device_name))
        ).scalars().all()
    return ([_without(r, "updated_at") for r in sessions],
            [_without(r, "updated_at") for r in devices])


# =============================================================== telemetry stays switched off
def test_the_telemetry_kind_can_be_read_but_not_created():
    assert "handheld_telemetry" in ingestors.known_log_formats()
    assert ingestors.creatable_log_formats() == ("m3_dotnet",)
    assert isinstance(ingestors.ingestor_for("handheld_telemetry"), HandheldTelemetryIngestor)


async def test_the_api_still_refuses_a_telemetry_source(clean):
    body = SshSourceCreate(name="handhelds", host="h.example", username="svc",
                           remote_log_dir="C:/logs/Telemetry", private_key_path="/keys/id",
                           log_format="handheld_telemetry")
    async with async_session() as s:
        with pytest.raises(HTTPException) as err:
            await create_ssh_source(body, customer=CC, repo=LogSshSourceRepository(s))
    assert err.value.status_code == 422


# =============================================================== a range becomes rows
async def test_a_range_is_stored_as_typed_events(clean):
    row_id = await _queue(clean, [_app_start(1), _event(2), _event(3, user="", warehouse="")])

    drained = await _drain()

    assert drained == {"claimed": 1, "ingested": 1, "failed": 0, "abandoned": 0}
    queued = await _range(row_id)
    assert (queued.status, queued.entries_inserted, queued.job_id) == (
        SourceObjectStatus.ingested, 3, None)
    start, call, before_sign_in = await _events()
    assert (start.event, start.seq, start.device_number) == ("session.app_start", 1, 0)
    assert (call.event, call.session_id, call.device_name) == ("net.call", SESSION_1, "DEV0001")
    assert (call.user_name, call.warehouse, call.company) == ("JSMITH", "AAA", None)
    assert (call.req_id, call.api_method, call.status, call.total_ms) == (
        "22-req-2", "GetToken", 200, 49)
    assert call.is_conn_reused is True and call.attrs["path"] == "/api/server/GetToken"
    assert call.device_at == datetime(2026, 12, 16, 11, 47, 2, tzinfo=timezone.utc)
    # the server writes wall-clock; December in the default zone is UTC
    assert call.server_at == datetime(2026, 12, 16, 10, 55, 8, 234000, tzinfo=timezone.utc)
    assert len(call.line_hash) == 64 and call.source_object_id == row_id
    assert (call.source_name, call.line_number) == ("src-handhelds", 2)
    assert (before_sign_in.user_name, before_sign_in.warehouse) == (None, None)
    assert not any(clean.rglob("TelemetryLog.txt")), "the ingested file is deleted"


async def test_nothing_of_a_telemetry_range_reaches_the_wms_tables(clean):
    await _queue(clean, [_event(1), _event(2)])

    await _drain()

    async with async_session() as s:
        for model in (LogEntry, LogRegroupPending, Job):
            assert await s.scalar(select(func.count()).select_from(model).where(
                model.customer_code == CC)) == 0, model.__tablename__


async def test_the_session_and_the_handheld_are_summed_up_from_the_events(clean):
    await _queue(clean, [
        _app_start(1, ts="2026-12-16T11:00:00.000Z"),
        _event(2, user="", warehouse="", number=0, ts="2026-12-16T11:00:05.000Z"),
        _event(3, user="JSMITH", warehouse="AAA", ts="2026-12-16T11:01:00.000Z"),
        _event(4, user="MJONES", warehouse="BBB", version="0.1.73",
               ts="2026-12-16T11:02:00.000Z"),
        _event(5, user="", warehouse="", version="0.1.73", ts="2026-12-16T11:03:00.000Z"),
    ])

    await _drain()

    (session,), (device,) = await _summaries()
    assert session["session_id"] == SESSION_1 and session["device_name"] == "DEV0001"
    assert session["device_number"] == 22, "0 means not configured yet and is not a number"
    assert (session["user_name"], session["warehouse"]) == ("MJONES", "BBB"), "the latest named"
    assert session["app_version"] == "0.1.73"
    assert (session["server_url"], session["model"], session["manufacturer"]) == (
        "http://wms-test:80", "CK67", "Honeywell")
    assert (session["os_sdk"], session["build"]) == ("34", "release")
    assert session["event_count"] == 5
    assert session["first_event_at"] == datetime(2026, 12, 16, 11, 0, 0, tzinfo=timezone.utc)
    assert session["last_event_at"] == datetime(2026, 12, 16, 11, 3, 0, tzinfo=timezone.utc)
    assert session["has_conflicting_duplicates"] is False
    assert (device["device_name"], device["session_count"]) == ("DEV0001", 1)
    assert (device["last_user_name"], device["last_warehouse"]) == ("MJONES", "BBB")
    assert (device["model"], device["app_version"], device["device_number"]) == (
        "CK67", "0.1.73", 22)


# =============================================================== the same lines, again
_TWO_SESSIONS = [
    _app_start(1, ts="2026-12-16T11:00:00.000Z"),
    _event(2, ts="2026-12-16T11:00:10.000Z"),
    _event(3, user="MJONES", warehouse="BBB", ts="2026-12-16T11:00:20.000Z"),
    _event(1, session=SESSION_2, event="session.app_start", user="", warehouse="", number=0,
           ts="2026-12-17T08:00:00.000Z", sdk=34, model="CK67", manufacturer="Honeywell",
           server="http://wms-test:80", build="release", version="0.1.73"),
    _event(2, session=SESSION_2, user="KLEE", warehouse="AAA", version="0.1.73",
           ts="2026-12-17T08:00:30.000Z"),
    _event(1, session="sess-0003", device="DEV0002", number=7, user="PQUINN",
           ts="2026-12-16T09:00:00.000Z"),
]


async def test_a_range_read_twice_stores_nothing_new_and_changes_no_summary(clean):
    await _queue(clean, _TWO_SESSIONS)
    await _drain()
    events_before, summaries_before = len(await _events()), await _summaries()

    second = await _queue(clean, _TWO_SESSIONS)
    await _drain()

    assert (await _range(second)).entries_inserted == 0
    assert len(await _events()) == events_before == 6
    assert await _summaries() == summaries_before
    assert await _rejected() == []


async def test_the_parts_of_a_file_in_any_order_end_in_the_same_rows(clean):
    """On two WMS machines one session is split over two files, and they arrive as they come."""
    await _queue(clean, _TWO_SESSIONS)
    await _drain()
    whole_events = [_without(e, "id", "ingested_at", "source_object_id", "line_number")
                    for e in await _events()]
    whole_summaries = await _summaries()

    for order in ([_TWO_SESSIONS[3:], _TWO_SESSIONS[:3]],
                  [_TWO_SESSIONS[1::2], _TWO_SESSIONS[0::2]]):
        await _cleanup()
        for part in order:
            await _queue(clean, part)
            await _drain()
        events = [_without(e, "id", "ingested_at", "source_object_id", "line_number")
                  for e in await _events()]
        assert events == whole_events
        assert await _summaries() == whole_summaries


async def test_the_same_line_twice_in_one_range_is_one_event(clean):
    row_id = await _queue(clean, [_event(1), _event(2), _event(1)])

    await _drain()

    assert (await _range(row_id)).entries_inserted == 2
    assert [e.seq for e in await _events()] == [1, 2]
    assert await _rejected() == []


# =============================================================== a look-alike line
async def test_a_line_that_claims_a_stored_identity_with_other_content_is_kept_not_counted(clean):
    await _queue(clean, [_event(1), _event(2)])
    await _drain()
    look_alike = _event(2, ts="2026-12-16T12:00:00.000Z", user="SOMEONE")

    row_id = await _queue(clean, [look_alike, _event(3)])
    await _drain()

    assert (await _range(row_id)).entries_inserted == 1
    events = await _events()
    assert [e.seq for e in events] == [1, 2, 3]
    assert events[1].user_name == "JSMITH", "the stored event is not overwritten"
    (kept,) = await _rejected()
    assert kept.reason == storage.CONFLICT_REASON
    assert json.loads(kept.raw_text)["user"] == "SOMEONE" and kept.line_number == 1
    assert kept.log_format == "handheld_telemetry" and kept.source_object_id == row_id
    (session,), _devices = await _summaries()
    assert session["event_count"] == 3 and session["has_conflicting_duplicates"] is True

    # the same look-alike read again adds no second copy and changes no count
    await _queue(clean, [look_alike])
    await _drain()
    assert len(await _rejected()) == 1 and len(await _events()) == 3


async def test_two_different_lines_with_one_identity_in_one_range_keep_the_first(clean):
    await _queue(clean, [_event(1, user="FIRST"), _event(1, user="SECOND")])

    await _drain()

    (event,) = await _events()
    assert event.user_name == "FIRST"
    (kept,) = await _rejected()
    assert kept.reason == storage.CONFLICT_REASON and kept.line_number == 2


# =============================================================== lines that are not events
async def test_a_line_the_parser_refuses_is_kept_and_the_lines_around_it_are_stored(clean):
    half = '{"ts":"2026-12-18T10:20:34'
    row_id = await _queue(clean, [_event(1), half, _event(2)])

    await _drain()

    assert (await _range(row_id)).status == SourceObjectStatus.ingested
    assert [e.seq for e in await _events()] == [1, 2]
    (kept,) = await _rejected()
    assert (kept.reason, kept.raw_text, kept.line_number) == ("not valid JSON", half, 2)
    assert kept.line_hash == parser.hash_of_line(half)

    await _queue(clean, [_event(1), half, _event(2)])       # read again
    await _drain()
    assert len(await _rejected()) == 1, "the same refused line is kept once"


async def test_a_record_the_database_refuses_is_kept_and_the_good_one_after_it_is_committed(
        clean, monkeypatch):
    """The parser lets nothing through that PostgreSQL refuses. This proves the second lock by
    pushing a NUL past the parser, as a gap in it one day would."""
    real = parser.parse_range

    def _let_a_nul_through(range_text):
        parsed = real(range_text)
        bad = parsed.events[1]
        fields = {name: getattr(bad, name) for name in bad.__dataclass_fields__}
        fields["user_name"] = "bad\x00user"
        parsed.events[1] = type(bad)(**fields)
        return parsed
    monkeypatch.setattr(parser, "parse_range", _let_a_nul_through)

    row_id = await _queue(clean, [_event(1), _event(2), _event(3)])
    drained = await _drain()

    assert drained["ingested"] == 1, "a refused record must not fail its range"
    assert (await _range(row_id)).entries_inserted == 2
    assert [e.seq for e in await _events()] == [1, 3], "the good record after the bad one"
    (kept,) = await _rejected()
    assert kept.reason.startswith(storage.DATABASE_REFUSED) and kept.line_number == 2
    assert json.loads(kept.raw_text)["seq"] == 2
    (session,), _devices = await _summaries()
    assert session["event_count"] == 2


async def test_an_outage_is_not_a_refusal_the_range_is_retried_and_nothing_is_stored(
        clean, monkeypatch):
    calls = {"n": 0}
    real = storage._insert

    async def _connection_lost(db, rows):
        calls["n"] += 1
        raise ConnectionResetError("connection to the database was lost")
    monkeypatch.setattr(storage, "_insert", _connection_lost)

    row_id = await _queue(clean, [_event(1), _event(2)])
    drained = await _drain()

    assert drained == {"claimed": 1, "ingested": 0, "failed": 1, "abandoned": 0}
    queued = await _range(row_id)
    assert (queued.status, queued.attempts) == (SourceObjectStatus.pending, 1)
    assert await _events() == [] and await _rejected() == []
    assert calls["n"] == 1, "no line-by-line attempt for a fault that is not about a record"

    # the database is back: the same range is stored whole
    monkeypatch.setattr(storage, "_insert", real)
    async with async_session() as s:
        queued = await s.get(LogSourceObject, row_id)
        queued.available_at = func.clock_timestamp()
        await s.commit()
    assert (await _drain())["ingested"] == 1
    assert [e.seq for e in await _events()] == [1, 2]


def test_only_a_fault_of_one_record_counts_as_a_record_error():
    from asyncpg import exceptions as pg_errors
    from sqlalchemy.exc import DBAPIError, OperationalError

    nul = DBAPIError("INSERT", {}, pg_errors.CharacterNotInRepertoireError("0x00"))
    timeout = OperationalError("INSERT", {}, pg_errors.QueryCanceledError("statement timeout"))
    deadlock = DBAPIError("INSERT", {}, pg_errors.DeadlockDetectedError("deadlock"))

    assert storage.is_record_error(nul)
    assert storage.is_record_error(UnicodeEncodeError("utf-8", "\ud800", 0, 1, "surrogate"))
    assert not storage.is_record_error(timeout)
    assert not storage.is_record_error(deadlock)
    assert not storage.is_record_error(ConnectionResetError("lost"))


# =============================================================== a WMS range that holds telemetry
_WMS_LINE = ("2026-08-05 12:00:00,000 (BENCHUSER) [1] DEBUG "
             "Server.CommonCode.ApiLogHandler MoveNext - REQUEST: http://x/api/test\n")


async def test_a_wms_range_that_starts_with_telemetry_is_abandoned_and_stores_nothing(clean):
    row_id = await _queue(clean, [_event(1), _event(2)], log_format="m3_dotnet")

    drained = await _drain()

    assert drained == {"claimed": 1, "ingested": 0, "failed": 0, "abandoned": 1}
    queued = await _range(row_id)
    assert queued.status == SourceObjectStatus.abandoned and queued.attempts == 1
    assert "handheld telemetry" in queued.last_error
    async with async_session() as s:
        assert await s.scalar(select(func.count()).select_from(LogEntry).where(
            LogEntry.customer_code == CC)) == 0
    assert await _events() == []


async def test_a_wms_range_that_begins_inside_a_json_body_is_still_ingested(clean):
    """A range can begin in the middle of a multi-line WMS entry whose body is JSON, so a
    leading `{` proves nothing; only a line that IS a telemetry event does."""
    for start in ('{\n  "Result": "OK"\n}\n', '{"Result":"OK","Records":3}\n'):
        row_id = await _queue(clean, [], log_format="m3_dotnet", text=start + _WMS_LINE)
        await _drain()
        assert (await _range(row_id)).status == SourceObjectStatus.ingested, start


# =============================================================== from the fetcher to the tables
async def test_a_telemetry_file_goes_from_the_fetcher_through_the_queue_into_its_tables(clean):
    """The whole path, with the two things the fetcher adds: a half-written line is left for
    the next poll, and a rotation reads only what is new."""
    src = LogSshSource(customer_code=CC, name="src-handhelds", host=f"h-{uuid.uuid4().hex[:6]}.x",
                       username="svc", remote_log_dir="C:/logs/Telemetry",
                       file_glob="TelemetryLog.txt*", log_format=log_formats.HANDHELD_TELEMETRY)
    async with async_session() as s:
        s.add(src)
        await s.commit()
        await s.refresh(src)
    active, rotated = "C:/logs/Telemetry/TelemetryLog.txt", "C:/logs/Telemetry/TelemetryLog.txt.1"
    one, two, three, four = (_event(n) + "\n" for n in (1, 2, 3, 4))
    files = {active: ((one + two[:40]).encode(), 1000.0)}

    patch = pytest.MonkeyPatch()
    try:
        patch.setattr(settings, "handheld_telemetry_sources_enabled", True)
        _patch_sftp(patch, files)
        await remote_fetcher._fetch_source(src, LogSshFetchMode.incremental, None)
        await _drain()
        assert [e.seq for e in await _events()] == [1], "the half line is not stored, nor refused"
        assert await _rejected() == []

        files.clear()
        files.update({rotated: ((one + two + three).encode(), 1001.0),
                      active: (four.encode(), 1002.0)})
        await remote_fetcher._fetch_source(src, LogSshFetchMode.incremental, None)
        await _drain()
        assert [e.seq for e in await _events()] == [1, 2, 3, 4]
        assert await _rejected() == []
        async with async_session() as s:
            inserted = (await s.execute(select(LogSourceObject.entries_inserted).where(
                LogSourceObject.customer_code == CC).order_by(LogSourceObject.created_at))
            ).scalars().all()
        assert sorted(inserted) == [1, 1, 2], "no event was parsed twice"
    finally:
        patch.undo()


# =============================================================== deleting a data space
async def test_purging_a_data_space_removes_its_telemetry_and_its_refused_lines(clean):
    """These tables have no foreign key to anything, so nothing cascades to them."""
    from app.services.logspace_cleanup import purge_logspace

    other = "TEST_CHUNK364_KEPT"
    async with async_session() as s:
        s.add(Customer(customer_code=CC, display_name="purge test"))
        await s.commit()
    try:
        await _queue(clean, [_event(1), '{"half', _event(2)])
        await _drain()
        async with async_session() as s:
            s.add(HandheldDevice(customer_code=other, device_name="DEV9", session_count=1,
                                 first_seen_at=datetime.now(timezone.utc),
                                 last_seen_at=datetime.now(timezone.utc)))
            await s.commit()
        assert len(await _events()) == 2 and len(await _rejected()) == 1

        async with async_session() as s:
            assert await purge_logspace(s, CC) is True

        assert await _events() == [] and await _rejected() == []
        assert await _summaries() == ([], [])
        async with async_session() as s:
            assert await s.scalar(select(func.count()).select_from(HandheldDevice).where(
                HandheldDevice.customer_code == other)) == 1, "another space is not touched"
    finally:
        async with async_session() as s:
            await s.execute(delete(HandheldDevice).where(HandheldDevice.customer_code == other))
            await s.execute(delete(Customer).where(Customer.customer_code == CC))
            await s.commit()


# =============================================================== review fixes (Codex, 18 Dec)
def _refuse_events(monkeypatch, *positions: int) -> None:
    """Push a NUL past the parser into the events at these positions, so PostgreSQL refuses
    exactly those records."""
    real = parser.parse_range

    def _with_nul(range_text):
        parsed = real(range_text)
        for position in positions:
            bad = parsed.events[position]
            fields = {name: getattr(bad, name) for name in bad.__dataclass_fields__}
            fields["exception"] = "bad\x00value"
            parsed.events[position] = type(bad)(**fields)
        return parsed
    monkeypatch.setattr(parser, "parse_range", _with_nul)


async def test_when_the_first_line_of_an_identity_is_refused_the_next_valid_one_is_stored(
        clean, monkeypatch):
    """The first line STORED wins, not the first line read: a line the database refuses has not
    taken the identity, so the valid line after it must not be called a conflict and dropped."""
    _refuse_events(monkeypatch, 0)
    row_id = await _queue(clean, [_event(1, user="REFUSED"), _event(1, user="VALID"), _event(2)])

    await _drain()

    assert (await _range(row_id)).entries_inserted == 2
    events = await _events()
    assert [(e.seq, e.user_name) for e in events] == [(1, "VALID"), (2, "JSMITH")]
    (kept,) = await _rejected()
    assert kept.reason.startswith(storage.DATABASE_REFUSED) and kept.line_number == 1
    (session,), _devices = await _summaries()
    assert session["event_count"] == 2 and session["has_conflicting_duplicates"] is False


async def test_after_a_refused_first_line_the_stored_one_wins_over_a_later_different_one(
        clean, monkeypatch):
    _refuse_events(monkeypatch, 0)
    await _queue(clean, [_event(1, user="REFUSED"), _event(1, user="STORED"),
                         _event(1, user="LATER"), _event(1, user="STORED")])

    await _drain()

    (event,) = await _events()
    assert event.user_name == "STORED"
    reasons = sorted((line.line_number, line.reason.split(":")[0]) for line in await _rejected())
    assert reasons == [(1, storage.DATABASE_REFUSED), (3, storage.CONFLICT_REASON)], \
        "line 4 repeats the stored line exactly and is neither stored nor refused"


async def test_when_every_line_of_an_identity_is_refused_nothing_is_stored_for_it(
        clean, monkeypatch):
    _refuse_events(monkeypatch, 0, 1)
    await _queue(clean, [_event(1, user="A"), _event(1, user="B"), _event(2)])

    await _drain()

    assert [e.seq for e in await _events()] == [2]
    assert [line.reason.split(":")[0] for line in await _rejected()] == [
        storage.DATABASE_REFUSED, storage.DATABASE_REFUSED]


async def test_a_wms_range_is_read_from_disk_once(clean, monkeypatch):
    """The telemetry guard looks at the first line; it must not cost a second read of a range
    that can be megabytes, on a disk that is the slow part of this server."""
    from app.persistence.storage.local import LocalStorage

    loads = []
    real_load = LocalStorage.load

    async def _counting_load(self, key):
        loads.append(key)
        return await real_load(self, key)
    monkeypatch.setattr(LocalStorage, "load", _counting_load)
    row_id = await _queue(clean, [], log_format="m3_dotnet", text=_WMS_LINE)

    await _drain()

    assert (await _range(row_id)).status == SourceObjectStatus.ingested
    assert len(loads) == 1


async def test_a_full_wipe_of_a_data_space_removes_its_telemetry_too(clean):
    """DELETE /logs/data?confirm=true already removed queued telemetry ranges and their files;
    leaving the stored telemetry behind made the wipe neither WMS-only nor all logs."""
    from app.api.v1.logs import delete_log_data

    await _queue(clean, [_event(1), '{"half', _event(2)])
    await _drain()
    await _queue(clean, [_event(3)])                     # still waiting in the queue

    async with async_session() as s:
        out = await delete_log_data(customer=CC, date_from=None, date_to=None, confirm=True, db=s)

    assert out["handheld_events_deleted"] == 2 and out["queued_objects_deleted"] == 2
    assert await _events() == [] and await _rejected() == []
    assert await _summaries() == ([], [])
    assert not any(clean.rglob("TelemetryLog.txt"))


def test_the_telemetry_guard_looks_at_a_bounded_prefix_and_copies_nothing_else():
    """Splitting 32 MiB on its first newline allocates the other 32 MiB just to drop it."""
    import tracemalloc

    from app.services.source_ingestion import wms_server_log

    first_line = _WMS_LINE.encode()
    big = first_line + b"x" * (32 * 1024 * 1024)

    tracemalloc.start()
    wms_server_log._refuse_handheld_telemetry(big)
    _current, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()

    assert peak < 1024 * 1024, f"the guard allocated {peak} bytes for a first-line check"


def test_the_guard_still_refuses_telemetry_and_passes_everything_else():
    from app.services.source_ingestion import wms_server_log

    refuse = wms_server_log._refuse_handheld_telemetry
    with pytest.raises(wms_server_log.WrongLogFormat):
        refuse((_event(1) + "\n" + _event(2) + "\n").encode())
    with pytest.raises(wms_server_log.WrongLogFormat):
        refuse(b"\xef\xbb\xbf\r\n  " + _event(1).encode())          # byte order mark, no newline
    refuse(_WMS_LINE.encode())
    refuse(b"")
    refuse(b'{"Result":"OK"}\n' + _WMS_LINE.encode())                # JSON, but not an event
    refuse(b"{" + b"x" * 200_000)                                    # one endless line
