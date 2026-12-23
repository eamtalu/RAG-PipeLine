"""Chunk 365: who may read handheld telemetry, how it is switched on, and how long it is kept.

- The four telemetry tables join the scoped data registry as "a person who may see every site";
  a table outside the registry cannot be read through a scoped session at all.
- Switching telemetry on is one setting, `handheld_telemetry_sources_enabled`. Off (the
  default), no source can be created with the kind, and the form is not offered it.
- `handheld_events` is not partitioned, so retention deletes in small batches by `ingested_at`
  (when we stored the row, never the handheld's own clock) and brings sessions and handhelds
  in step in the same transaction.
- A range that holds sessions of more than one WMS server is reported.
"""

import uuid
from datetime import datetime, timedelta, timezone

import pytest
from fastapi import HTTPException
from sqlalchemy import delete, func, select, text

from app.settings import settings
from app.config.database import async_session
from app.api.v1.log_sources import SshSourceCreate, create_ssh_source, list_log_formats
from app.persistence.models.handheld_telemetry import (
    HandheldDevice, HandheldEvent, HandheldSession,
)
from app.persistence.models.log_ssh_source import LogSshSource
from app.persistence.models.source_rejected_line import SourceRejectedLine
from app.persistence.repositories.log_ssh_source_repository import LogSshSourceRepository
from app.services.scoped_data import registry
from app.services.source_ingestion import ingestors
from app.services.source_ingestion.handheld_telemetry import retention
from app.services.workers import log_partition_worker

from tests.test_handheld_telemetry_storage_chunk364 import (  # noqa: F401 - `clean` is a fixture
    CC, SESSION_1, SESSION_2, _app_start, _drain, _event, _events, _queue, _rejected, _summaries,
    clean,
)

TELEMETRY_TABLES = ("handheld_events", "handheld_sessions", "handheld_devices",
                    "source_rejected_lines")


# =============================================================== who may read it
def test_the_telemetry_tables_are_read_by_site_or_only_by_a_person_who_sees_every_site():
    # chunk 423 (owner, 23 Dec 2026): a line and an app run are read by whoever may see their
    # site, from every company there; the rest still needs every site
    by_site = {"handheld_events": registry.AtHandheldSite,
               "handheld_sessions": registry.AtHandheldSite}
    for table in TELEMETRY_TABLES:
        assert isinstance(registry.BY_TABLE[table], by_site.get(table, registry.AllSitesOnly)), table


async def test_the_database_has_the_reader_policy_on_each_of_them():
    async with async_session() as db:
        with_policy = set((await db.execute(text(
            "SELECT tablename FROM pg_policies WHERE schemaname = 'public' "
            "AND tablename = ANY(:tables)"), {"tables": list(TELEMETRY_TABLES)})).scalars().all())
    assert with_policy == set(TELEMETRY_TABLES)


# =============================================================== switching it on
def _telemetry_source() -> SshSourceCreate:
    return SshSourceCreate(name="wms-1-handhelds", host="h.example", username="svc",
                           remote_log_dir="C:/logs/Telemetry", file_glob="TelemetryLog.txt*",
                           private_key_path="/keys/id", log_format="handheld_telemetry")


async def test_with_the_switch_off_a_telemetry_source_is_refused_and_not_offered(clean):
    assert settings.handheld_telemetry_sources_enabled is False, "off is the shipped default"
    assert ingestors.creatable_log_formats() == ("m3_dotnet",)
    assert await list_log_formats(customer=CC) == {
        "log_formats": [{"key": "m3_dotnet", "label": "WMS server log"}]}
    async with async_session() as s:
        with pytest.raises(HTTPException) as err:
            await create_ssh_source(_telemetry_source(), customer=CC,
                                    repo=LogSshSourceRepository(s))
    assert err.value.status_code == 422


async def test_with_the_switch_on_a_telemetry_source_can_be_created_and_is_offered(
        clean, monkeypatch):
    monkeypatch.setattr(settings, "handheld_telemetry_sources_enabled", True)

    assert await list_log_formats(customer=CC) == {"log_formats": [
        {"key": "m3_dotnet", "label": "WMS server log"},
        {"key": "handheld_telemetry", "label": "Handheld telemetry"}]}
    async with async_session() as s:
        out = await create_ssh_source(_telemetry_source(), customer=CC,
                                      repo=LogSshSourceRepository(s))

    assert (out["log_format"], out["log_format_label"]) == (
        "handheld_telemetry", "Handheld telemetry")
    async with async_session() as s:
        stored = await s.scalar(select(LogSshSource.log_format).where(
            LogSshSource.customer_code == CC))
    assert stored == "handheld_telemetry"


async def test_a_wms_source_says_its_kind_in_words(clean):
    body = SshSourceCreate(name="wms-1", host="h.example", username="svc",
                           remote_log_dir="C:/logs", private_key_path="/keys/id")
    async with async_session() as s:
        out = await create_ssh_source(body, customer=CC, repo=LogSshSourceRepository(s))
    assert (out["log_format"], out["log_format_label"]) == ("m3_dotnet", "WMS server log")


# =============================================================== retention
async def _age(days: int, *, session: str | None = None, seqs: tuple[int, ...] = ()) -> None:
    """Make stored events look as if we stored them `days` ago."""
    stored_at = datetime.now(timezone.utc) - timedelta(days=days)
    statement = "UPDATE handheld_events SET ingested_at = :at WHERE customer_code = :cc"
    params: dict = {"at": stored_at, "cc": CC}
    if session is not None:
        statement += " AND session_id = :session"
        params["session"] = session
    if seqs:
        statement += " AND seq = ANY(:seqs)"
        params["seqs"] = list(seqs)
    async with async_session() as s:
        await s.execute(text(statement), params)
        await s.commit()


async def test_expired_events_go_and_the_summaries_follow(clean, monkeypatch):
    monkeypatch.setattr(settings, "handheld_events_retention_days", 60)
    await _queue(clean, [
        _event(1), _event(2), _event(3),                                  # session 1, DEV0001
        _event(1, session=SESSION_2, device="DEV0002", user="KLEE"),      # session 2, DEV0002
        _event(2, session=SESSION_2, device="DEV0002", user="KLEE"),
        _event(3, session=SESSION_2, device="DEV0002", user="MJONES"),
    ])
    await _drain()
    await _age(61, session=SESSION_1)                 # all of session 1 is past retention
    await _age(61, session=SESSION_2, seqs=(1, 2))    # and two of the three of session 2

    pruned = await retention.prune_once()

    assert pruned == {"events": 5, "sessions": 1, "devices": 1, "rejected_lines": 0}
    assert [(e.session_id, e.seq) for e in await _events()] == [(SESSION_2, 3)]
    (session,), (device,) = await _summaries()
    assert (session["session_id"], session["event_count"]) == (SESSION_2, 1), \
        "a session that lost events counts only what is left"
    assert session["user_name"] == "MJONES"
    assert (device["device_name"], device["session_count"]) == ("DEV0002", 1)

    assert await retention.prune_once() == {
        "events": 0, "sessions": 0, "devices": 0, "rejected_lines": 0}


async def test_age_is_counted_from_when_we_stored_the_row_not_from_the_handhelds_clock(
        clean, monkeypatch):
    monkeypatch.setattr(settings, "handheld_events_retention_days", 60)
    await _queue(clean, [
        _event(1, ts="2019-01-01T00:00:00.000Z"),     # a handheld whose clock is years behind
        _event(2, ts="2031-01-01T00:00:00.000Z"),     # and one years ahead
    ])
    await _drain()

    assert (await retention.prune_once())["events"] == 0, "both were stored a moment ago"

    await _age(61)
    assert (await retention.prune_once())["events"] == 2, "both go once WE had them 61 days"


async def test_one_pass_is_bounded_and_the_next_pass_takes_the_rest(clean, monkeypatch):
    monkeypatch.setattr(settings, "handheld_events_retention_days", 60)
    monkeypatch.setattr(settings, "handheld_retention_batch_rows", 2)
    await _queue(clean, [_event(n) for n in range(1, 8)])               # 7 events
    await _drain()
    await _age(61)

    monkeypatch.setattr(settings, "handheld_retention_max_batches", 2)
    assert (await retention.prune_once())["events"] == 4, "two batches of two, then it stops"
    (session,), _devices = await _summaries()
    assert session["event_count"] == 3, "the summary is right between passes too"

    monkeypatch.setattr(settings, "handheld_retention_max_batches", 20)
    pruned = await retention.prune_once()
    assert (pruned["events"], pruned["sessions"], pruned["devices"]) == (3, 1, 1)
    assert await _events() == [] and await _summaries() == ([], [])


FAIR_SPACES = ("TEST_CHUNK365_FAIR_A", "TEST_CHUNK365_FAIR_B", "TEST_CHUNK365_FAIR_C")


@pytest.fixture
async def expired_backlogs(clean, monkeypatch):
    """Six expired events in each of three data spaces, batches of two, two batches a pass."""
    monkeypatch.setattr(settings, "handheld_events_retention_days", 60)
    monkeypatch.setattr(settings, "handheld_retention_batch_rows", 2)
    monkeypatch.setattr(settings, "handheld_retention_max_batches", 2)
    monkeypatch.setattr(retention, "_served_last", None, raising=False)
    stored_at = datetime.now(timezone.utc) - timedelta(days=61)

    async def _left(spaces=FAIR_SPACES) -> list[int]:
        async with async_session() as s:
            return [await s.scalar(select(func.count()).select_from(HandheldEvent).where(
                HandheldEvent.customer_code == space)) for space in spaces]

    async def _fill(spaces) -> None:
        async with async_session() as s:
            s.add_all(HandheldEvent(
                customer_code=space, session_id="s", seq=seq, line_hash=f"{seq:064d}",
                device_at=stored_at, event="net.call", event_raw="net.call",
                device_name="DEV9", attrs={}, ingested_at=stored_at)
                for space in spaces for seq in range(1, 7))
            await s.commit()

    _left.fill = _fill
    _left.clean = clean
    yield _left
    async with async_session() as s:
        # the summaries too: a pass that prunes a data space writes its sessions and handhelds
        for model in (HandheldEvent, HandheldSession, HandheldDevice):
            await s.execute(delete(model).where(model.customer_code.in_(FAIR_SPACES)))
        await s.commit()


async def test_one_pass_shares_its_batches_between_the_data_spaces(expired_backlogs):
    await expired_backlogs.fill(FAIR_SPACES[:2])

    assert (await retention.prune_once())["events"] == 4

    assert await expired_backlogs(FAIR_SPACES[:2]) == [4, 4], \
        "one batch each: the first data space must not spend the whole pass"


async def test_a_data_space_a_pass_did_not_reach_goes_first_in_the_next_pass(expired_backlogs):
    await expired_backlogs.fill(FAIR_SPACES)                # three data spaces, two batches

    await retention.prune_once()
    assert await expired_backlogs() == [4, 4, 6]

    await retention.prune_once()
    assert await expired_backlogs() == [2, 4, 4], \
        "the pass starts after the data space served last, so none waits for ever"


async def _summary_rows_of(spaces) -> int:
    async with async_session() as s:
        return sum([await s.scalar(select(func.count()).select_from(model).where(
            model.customer_code.in_(spaces)))
            for model in (HandheldSession, HandheldDevice)])


@pytest.fixture
def first_space_fails(monkeypatch):
    """Every batch of the first data space times out; the others run as they are."""
    real_batch = retention._prune_events_batch

    async def _batch(customer_code, cutoff):
        if customer_code == FAIR_SPACES[0]:
            raise TimeoutError("canceling statement due to statement timeout")
        return await real_batch(customer_code, cutoff)

    monkeypatch.setattr(retention, "_prune_events_batch", _batch)


async def test_a_data_space_whose_batch_fails_does_not_stop_the_others(
        expired_backlogs, first_space_fails, monkeypatch, caplog):
    monkeypatch.setattr(settings, "handheld_retention_max_batches", 3)
    await expired_backlogs.fill(FAIR_SPACES)
    await _queue(expired_backlogs.clean, ['{"old half'])
    await _drain()
    async with async_session() as s:
        await s.execute(text("UPDATE source_rejected_lines SET created_at = :at "
                             "WHERE customer_code = :cc"),
                        {"at": datetime.now(timezone.utc) - timedelta(days=61), "cc": CC})
        await s.commit()

    with caplog.at_level("ERROR"):
        pruned = await retention.prune_once()

    assert await expired_backlogs() == [6, 4, 4], "the failed one is left, the others go on"
    assert pruned["rejected_lines"] == 1, "and the refused lines are still pruned"
    assert any("handheld.retention_batch_failed" in r.getMessage()
               and FAIR_SPACES[0] in r.getMessage() for r in caplog.records)


async def test_a_failing_data_space_is_tried_once_a_pass_and_loses_its_turn(
        expired_backlogs, first_space_fails):
    await expired_backlogs.fill(FAIR_SPACES)                # three data spaces, two batches

    await retention.prune_once()                            # A fails, B is served
    assert await expired_backlogs() == [6, 4, 6]

    await retention.prune_once()                            # starts after B: C, then A fails
    assert await expired_backlogs() == [6, 4, 4], \
        "the pass after a failure starts with the next data space, not with the failed one"


async def test_the_fairness_tests_leave_no_summaries_behind(expired_backlogs):
    assert await _summary_rows_of(FAIR_SPACES) == 0, "an earlier test left its summaries"
    await expired_backlogs.fill(FAIR_SPACES)
    await retention.prune_once()
    assert await _summary_rows_of(FAIR_SPACES) > 0, "a pass does write them, so cleanup matters"


async def test_old_refused_lines_go_and_fresh_ones_stay(clean, monkeypatch):
    monkeypatch.setattr(settings, "handheld_events_retention_days", 60)
    await _queue(clean, [_event(1), '{"old half', '{"fresh half'])
    await _drain()
    async with async_session() as s:
        await s.execute(text("UPDATE source_rejected_lines SET created_at = :at "
                             "WHERE customer_code = :cc AND raw_text = :raw"),
                        {"at": datetime.now(timezone.utc) - timedelta(days=61), "cc": CC,
                         "raw": '{"old half'})
        await s.commit()

    pruned = await retention.prune_once()

    assert pruned["rejected_lines"] == 1
    assert [line.raw_text for line in await _rejected()] == ['{"fresh half']


async def test_another_data_space_inside_its_retention_is_not_touched(clean, monkeypatch):
    monkeypatch.setattr(settings, "handheld_events_retention_days", 60)
    other = "TEST_CHUNK365_KEPT"
    now = datetime.now(timezone.utc)
    async with async_session() as s:
        s.add(HandheldEvent(customer_code=other, session_id="s", seq=1, line_hash="h" * 64,
                            device_at=now, event="net.call", event_raw="net.call",
                            device_name="DEV9", attrs={}, ingested_at=now))
        await s.commit()
    try:
        await _queue(clean, [_event(1)])
        await _drain()
        await _age(61)

        await retention.prune_once()

        async with async_session() as s:
            assert await s.scalar(select(func.count()).select_from(HandheldEvent).where(
                HandheldEvent.customer_code == other)) == 1
    finally:
        async with async_session() as s:
            await s.execute(delete(HandheldEvent).where(HandheldEvent.customer_code == other))
            await s.commit()


async def test_the_hourly_partition_tick_also_prunes_telemetry_and_survives_its_failure(
        monkeypatch):
    calls = {"partition": 0, "prune": 0}

    async def _partition_pass(db):
        calls["partition"] += 1
        return {}

    async def _prune():
        calls["prune"] += 1
        raise RuntimeError("the database went away")
    monkeypatch.setattr(log_partition_worker, "run_once", _partition_pass)
    monkeypatch.setattr(log_partition_worker, "report", lambda stats: None)
    monkeypatch.setattr(log_partition_worker.handheld_retention, "prune_once", _prune)

    await log_partition_worker._tick()          # must not raise

    assert calls == {"partition": 1, "prune": 1}


# =============================================================== live and test in one file
async def test_a_range_with_sessions_of_two_wms_servers_is_reported(clean, caplog):
    other_server = _event(1, session=SESSION_2, event="session.app_start", user="", warehouse="",
                          number=0, sdk=34, model="CK67", manufacturer="Honeywell",
                          server="http://wms-live:80", build="release")
    await _queue(clean, [_app_start(1), _event(2), other_server])

    with caplog.at_level("WARNING"):
        await _drain()

    mixed = [r.getMessage() for r in caplog.records if "handheld.server_mixed" in r.getMessage()]
    assert len(mixed) == 1
    assert "http://wms-live:80" in mixed[0] and "http://wms-test:80" in mixed[0]
    assert len(await _events()) == 3, "it is a warning; the events are stored"


async def test_a_range_of_one_wms_server_is_not_reported(clean, caplog):
    await _queue(clean, [_app_start(1), _event(2), _event(1, session=SESSION_2)])

    with caplog.at_level("WARNING"):
        await _drain()

    assert not [r for r in caplog.records if "handheld.server_mixed" in r.getMessage()]


# =============================================================== review fixes (Codex, 18 Dec)
# --- rolling the access migration back must not leave the reader able to read everything
def _access_migration():
    import importlib.util
    from pathlib import Path

    path = next(Path("alembic/versions").glob("c1e3a5b7d9f0_*.py"))
    spec = importlib.util.spec_from_file_location("chunk365_access_migration", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_rollback_takes_the_readers_rights_away_before_the_row_rule():
    statements = _access_migration().access_removal_statements(has_reader_role=True)

    revokes = [s for s in statements if s.startswith("REVOKE")]
    assert revokes == [f"REVOKE ALL ON {table} FROM rag_agent" for table in TELEMETRY_TABLES]
    first_disable = next(i for i, s in enumerate(statements) if "DISABLE ROW LEVEL SECURITY" in s)
    assert max(statements.index(s) for s in revokes) < first_disable, \
        "with the rule gone and the right still there, one customer would read another"
    assert not [s for s in _access_migration().access_removal_statements(has_reader_role=False)
                if s.startswith("REVOKE")]


async def test_after_a_rollback_the_reader_can_read_no_customers_telemetry():
    """Two data spaces. Before the rollback the reader sees its own; after it, nothing at all,
    which is the only safe answer once the row rule is gone."""
    from sqlalchemy.exc import DBAPIError

    now = datetime.now(timezone.utc)
    mine, theirs = "TEST_CHUNK365_MINE", "TEST_CHUNK365_THEIRS"
    async with async_session() as db:
        if not await db.scalar(text("SELECT 1 FROM pg_roles WHERE rolname = 'rag_agent'")):
            pytest.skip("the reader role does not exist in this database")
        try:
            for customer in (mine, theirs):
                db.add(HandheldEvent(customer_code=customer, session_id="s", seq=1,
                                     line_hash="h" * 64, device_at=now, event="net.call",
                                     event_raw="net.call", device_name="DEV", attrs={},
                                     ingested_at=now))
            await db.flush()
            read = text("SELECT customer_code FROM handheld_events "
                        "WHERE customer_code LIKE 'TEST_CHUNK365_%'")

            await db.execute(text("SET LOCAL ROLE rag_agent"))
            await db.execute(text("SELECT set_config('app.reader_customer', :c, true)"),
                             {"c": mine})
            assert (await db.execute(read)).scalars().all() == [mine], "the row rule, before"
            await db.execute(text("RESET ROLE"))

            for statement in _access_migration().access_removal_statements(has_reader_role=True):
                await db.execute(text(statement))

            await db.execute(text("SET LOCAL ROLE rag_agent"))
            with pytest.raises(DBAPIError) as refused:
                await db.execute(read)
            assert "permission denied" in str(refused.value)
        finally:
            await db.rollback()      # the rollback of the migration is undone: nothing is changed


# --- a handheld a session no longer names must not keep counting it
async def test_retention_drops_the_handheld_a_session_no_longer_names(clean, monkeypatch):
    """A session takes its handheld from its latest line. When that line expires the session
    names the earlier handheld again, and the later one has no session left."""
    monkeypatch.setattr(settings, "handheld_events_retention_days", 60)
    await _queue(clean, [_event(1, device="DEV-EARLIER"), _event(2, device="DEV-LATER")])
    await _drain()
    assert [d["device_name"] for d in (await _summaries())[1]] == ["DEV-LATER"]
    await _age(61, seqs=(2,))

    pruned = await retention.prune_once()

    sessions, devices = await _summaries()
    assert sessions[0]["device_name"] == "DEV-EARLIER"
    assert [d["device_name"] for d in devices] == ["DEV-EARLIER"], \
        "DEV-LATER has no session left and must not stay as a summary"
    assert (pruned["events"], pruned["devices"]) == (1, 1)


async def test_a_later_range_that_moves_a_session_drops_the_handheld_it_left(clean):
    await _queue(clean, [_event(1, device="DEV-EARLIER")])
    await _drain()
    assert [d["device_name"] for d in (await _summaries())[1]] == ["DEV-EARLIER"]

    await _queue(clean, [_event(2, device="DEV-LATER")])
    await _drain()

    assert [d["device_name"] for d in (await _summaries())[1]] == ["DEV-LATER"]


async def test_a_handheld_with_another_session_stays_when_one_session_leaves_it(clean):
    await _queue(clean, [_event(1, device="DEV-EARLIER"),
                         _event(1, session=SESSION_2, device="DEV-EARLIER")])
    await _drain()

    await _queue(clean, [_event(2, device="DEV-LATER")])
    await _drain()

    devices = {d["device_name"]: d["session_count"] for d in (await _summaries())[1]}
    assert devices == {"DEV-EARLIER": 1, "DEV-LATER": 1}


# --- a source that shows another WMS server than before, one range at a time
def _start(session: str, server: str, seq: int = 1) -> str:
    return _event(seq, session=session, event="session.app_start", user="", warehouse="",
                  number=0, sdk=34, model="CK67", manufacturer="Honeywell", server=server,
                  build="release")


async def test_a_source_that_shows_another_wms_server_than_before_is_reported(clean, caplog):
    """Each range alone holds one server, so a check inside one range would stay silent."""
    await _queue(clean, [_start(SESSION_1, "http://wms-test:80"), _event(2)])
    with caplog.at_level("WARNING"):
        await _drain()
    assert not [r for r in caplog.records if "handheld.server_mixed" in r.getMessage()]

    await _queue(clean, [_start(SESSION_2, "http://wms-live:80")])
    with caplog.at_level("WARNING"):
        await _drain()

    mixed = [r.getMessage() for r in caplog.records if "handheld.server_mixed" in r.getMessage()]
    assert len(mixed) == 1
    assert "http://wms-live:80" in mixed[0] and "http://wms-test:80" in mixed[0]


async def test_the_servers_each_source_has_shown_can_be_listed(clean):
    from app.services.source_ingestion.handheld_telemetry import storage

    await _queue(clean, [_start(SESSION_1, "http://wms-test:80"), _event(2),
                         _start(SESSION_2, "http://wms-live:80"), _event(1, session="sess-0003")])
    await _drain()

    async with async_session() as db:
        seen = await storage.servers_by_source(db, CC)

    assert seen == {"src-handhelds": {"http://wms-live:80": 1, "http://wms-test:80": 1}}, \
        "the session with no stored app start says no server and is not counted"


# --- the switch stops existing telemetry sources too, not only new ones
async def test_with_the_switch_off_an_existing_telemetry_source_is_not_fetched(
        clean, monkeypatch):
    from app.persistence.models.log_source_object import LogSourceObject
    from app.persistence.models.log_ssh_fetch_run import LogSshFetchMode
    from app.services.mnp_log_ingestion.remote import remote_fetcher
    from tests.test_ssh_hardening_chunk2 import _patch_sftp

    async with async_session() as s:
        telemetry = LogSshSource(customer_code=CC, name="a-handhelds", host="h1.example",
                                 username="svc", remote_log_dir="C:/logs/Telemetry",
                                 file_glob="TelemetryLog.txt*", log_format="handheld_telemetry")
        wms = LogSshSource(customer_code=CC, name="b-wms", host="h2.example", username="svc",
                           remote_log_dir="C:/logs", file_glob="*.log")
        s.add_all([telemetry, wms])
        await s.commit()
    _patch_sftp(monkeypatch, {"C:/logs/file.txt": (b"line\n", 1000.0)})

    assert settings.handheld_telemetry_sources_enabled is False
    async with async_session() as s:
        agg = await remote_fetcher.fetch_now(s, CC, mode=LogSshFetchMode.incremental,
                                             drive_breaker=True)

    assert [x["source"] for x in agg["skipped"]] == ["a-handhelds"]
    assert "switched off" in agg["skipped"][0]["reason"]
    assert agg["errors"] == [] and [b["source"] for b in agg["by_source"]] == ["b-wms"]
    async with async_session() as s:
        queued = (await s.execute(select(LogSourceObject.source_name).where(
            LogSourceObject.customer_code == CC))).scalars().all()
        failures = await s.scalar(select(LogSshSource.consecutive_failures).where(
            LogSshSource.name == "a-handhelds", LogSshSource.customer_code == CC))
    assert queued == ["b-wms"] and failures == 0, "skipped, not failed: the server is fine"


async def test_with_the_switch_off_telemetry_already_queued_is_still_stored(clean):
    """A queued range's checkpoint has already moved past its bytes; not parsing it loses them."""
    assert settings.handheld_telemetry_sources_enabled is False
    await _queue(clean, [_event(1), _event(2)])

    assert (await _drain())["ingested"] == 1
    assert len(await _events()) == 2


# =============================================================== review round 2 (Codex, 18 Dec)
# --- ingestion and retention at the same moment must not leave a wrong count
async def _count_and_events() -> tuple[int, list[int]]:
    (session,), _devices = await _summaries()
    return session["event_count"], [e.seq for e in await _events()]


async def test_retention_waits_for_an_ingestion_of_the_same_data_space_to_finish(
        clean, monkeypatch):
    """Two transactions. Without the lock each recomputes the count from what IT sees: ingestion
    counts the old event that retention is deleting, retention misses the event ingestion is
    adding, and whichever writes last leaves a count that matches no moment."""
    import asyncio

    from app.services.source_ingestion.handheld_telemetry import storage

    monkeypatch.setattr(settings, "handheld_events_retention_days", 60)
    await _queue(clean, [_event(1), _event(2)])
    await _drain()
    await _age(61, seqs=(1,))

    inside_ingestion, let_ingestion_finish = asyncio.Event(), asyncio.Event()
    real_refresh = storage.refresh_summaries

    async def _pause_before_the_summaries(db, customer_code, touched):
        inside_ingestion.set()
        await let_ingestion_finish.wait()
        return await real_refresh(db, customer_code, touched)
    monkeypatch.setattr(storage, "refresh_summaries", _pause_before_the_summaries)

    await _queue(clean, [_event(3)])
    ingestion = asyncio.create_task(_drain())
    await asyncio.wait_for(inside_ingestion.wait(), timeout=10)    # event 3 in, not committed

    pruning = asyncio.create_task(retention.prune_once())
    await asyncio.sleep(0.5)
    did_retention_wait = not pruning.done()

    let_ingestion_finish.set()                # always, or a failure here would hang the run
    await asyncio.wait_for(ingestion, timeout=10)
    await asyncio.wait_for(pruning, timeout=10)

    assert did_retention_wait, "retention must wait while ingestion holds the data space"

    assert await _count_and_events() == (2, [2, 3])


async def test_ingestion_waits_for_a_retention_pass_of_the_same_data_space_to_finish(
        clean, monkeypatch):
    import asyncio

    from app.services.source_ingestion.handheld_telemetry import storage

    monkeypatch.setattr(settings, "handheld_events_retention_days", 60)
    await _queue(clean, [_event(1), _event(2)])
    await _drain()
    await _age(61, seqs=(1,))

    inside_retention, let_retention_finish = asyncio.Event(), asyncio.Event()
    real_refresh = storage.refresh_sessions

    async def _pause_before_the_sessions(db, customer_code, session_ids):
        if not inside_retention.is_set():
            inside_retention.set()
            await let_retention_finish.wait()
        return await real_refresh(db, customer_code, session_ids)
    monkeypatch.setattr(storage, "refresh_sessions", _pause_before_the_sessions)

    pruning = asyncio.create_task(retention.prune_once())
    await asyncio.wait_for(inside_retention.wait(), timeout=10)    # event 1 out, not committed

    await _queue(clean, [_event(3)])
    ingestion = asyncio.create_task(_drain())
    await asyncio.sleep(0.5)
    did_ingestion_wait = not ingestion.done()

    let_retention_finish.set()                # always, or a failure here would hang the run
    await asyncio.wait_for(pruning, timeout=10)
    await asyncio.wait_for(ingestion, timeout=10)

    assert did_ingestion_wait, "ingestion must wait while retention holds the data space"

    assert await _count_and_events() == (2, [2, 3])


async def test_two_data_spaces_do_not_wait_for_each_other(clean):
    from app.services.source_ingestion.handheld_telemetry import storage

    async with async_session() as one, async_session() as other:
        await storage.lock_data_space(one, CC)
        await storage.lock_data_space(other, CC + "_OTHER")        # returns at once
        await other.rollback()
        await one.rollback()


# --- the source check must not read the event history
async def test_the_source_check_reads_the_app_start_index_not_the_event_history(clean):
    from app.services.source_ingestion.handheld_telemetry import storage

    await _queue(clean, [_start(SESSION_1, "http://wms-test:80"), _event(2), _event(3)])
    await _drain()

    async with async_session() as db:
        await db.execute(text("SET LOCAL enable_seqscan = off"))
        plan = "\n".join((await db.execute(
            text("EXPLAIN " + storage.SERVERS_OF_SOURCE_SQL),
            {"customer_code": CC, "source_name": "src-handhelds"})).scalars().all())
        seen = await storage.servers_of_source(db, CC, "src-handhelds")

    assert "ix_handheld_events_app_start_server" in plan, plan
    assert seen == ["http://wms-test:80"]


# =============================================================== search by person and date
EVENTS_OF_A_PERSON_SQL = """
    SELECT session_id, seq FROM handheld_events
    WHERE customer_code = :cc AND user_name = :user
      AND device_at >= CAST(:day AS timestamptz)
      AND device_at < CAST(:day AS timestamptz) + interval '1 day'
    ORDER BY device_at DESC LIMIT 100
"""


async def test_the_events_of_one_person_on_one_day_are_found_through_their_own_index(clean):
    """The owner's two first searches are by date and by person; date had an index already."""
    day = datetime(2026, 12, 1, tzinfo=timezone.utc)
    async with async_session() as db:
        # 60 days of 50 people in one data space, rolled back at the end: enough for the
        # planner to prefer the index that leads to one person over reading a whole day.
        await db.execute(text("""
            INSERT INTO handheld_events (id, customer_code, session_id, seq, line_hash,
                device_at, event, event_raw, device_name, user_name, attrs, ingested_at)
            SELECT gen_random_uuid(), :cc, 's' || (n % 500), n, lpad(n::text, 64, '0'),
                   CAST(:day AS timestamptz) - interval '30 days'
                       + (n % 86400) * interval '60 seconds',
                   'net.call', 'net.call', 'DEV' || (n % 14), 'USER' || (n % 50), '{}', now()
            FROM generate_series(1, 60000) AS n
        """), {"cc": CC, "day": day})
        await db.execute(text("ANALYZE handheld_events"))
        plan = "\n".join((await db.execute(
            text("EXPLAIN " + EVENTS_OF_A_PERSON_SQL),
            {"cc": CC, "user": "USER7", "day": day})).scalars().all())
        await db.rollback()

    assert "ix_handheld_events_customer_user" in plan, plan
    assert "Sort" not in plan, "the index gives the rows in time order already:\n" + plan
