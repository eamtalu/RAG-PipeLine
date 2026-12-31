"""Chunk 431: the Floor's pulse, so the page can tell a quiet floor from a feed that has stopped.

One small row per site that has a floor: when its floor was last worked out, and the moment since
which every source of the warehouse log that is switched on has answered.
"""
import json
import logging
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import delete

from app.config.database import async_session
from app.persistence.models.log_ssh_source import WMS_SERVER_LOG_FORMAT, LogSshSource
from app.services.floor.pulse import LogSource, pulse_row
from app.services.teams import floor_page
from app.services.teams.mirror import ChangeTracker, InMemoryMirrorWriter
from app.settings import settings
from tests.test_floor_page_chunk426 import ALPHA, FLOORS, NOW, _pick, _store, nothing_left_behind  # noqa: F401
from tests.test_sweeps_company_chunk286 import CC, clean  # noqa: F401

PULSE_KEY = "CO#701#SITE#AAA#FLOORPULSE"


@pytest.fixture(autouse=True)
async def no_sources_left_behind():
    yield
    async with async_session() as db:
        await db.execute(delete(LogSshSource).where(LogSshSource.customer_code == CC))
        await db.commit()


async def _source(name: str, *, answered_minutes_ago: float | None, enabled: bool = True, every: float | None = None,
                  log_format: str = WMS_SERVER_LOG_FORMAT, tripped: bool = False) -> None:
    """One source of a log as the fetcher leaves it; `tripped` is one its breaker switched off."""
    async with async_session() as db:
        db.add(LogSshSource(
            customer_code=CC, name=name, host="wms.invalid", username="reader", remote_log_dir="C:/logs",
            enabled=enabled, poll_interval_seconds=every, log_format=log_format,
            last_ok_at=None if answered_minutes_ago is None else NOW - timedelta(minutes=answered_minutes_ago),
            auto_disabled_at=NOW if tripped else None))
        await db.commit()


def _pulse_of(mirror: InMemoryMirrorWriter) -> dict | None:
    found = [row for (_pk, sk), row in mirror.items.items() if sk == PULSE_KEY]
    return json.loads(found[0].payload_json) if found else None


def test_the_log_is_read_since_the_moment_its_slowest_source_last_answered():
    at = lambda minute: datetime(2026, 12, 31, 15, minute, tzinfo=timezone.utc)  # noqa: E731
    two = pulse_row([LogSource(at(46), 10.0), LogSource(at(20), 60.0)])
    assert two == {"log_sources": 2, "log_read_at": "2026-12-31T15:20:00+00:00", "log_read_every": 60.0}
    # one source that never answered leaves nothing to say about when the whole log was read
    assert pulse_row([LogSource(at(46), 10.0), LogSource(None, 10.0)])["log_read_at"] is None
    assert pulse_row([]) == {"log_sources": 0, "log_read_at": None, "log_read_every": None}


async def test_the_sources_of_the_warehouse_log_that_are_switched_on_are_the_ones_that_count():
    await _source("one", answered_minutes_ago=1, every=10)
    await _source("two", answered_minutes_ago=26)
    await _source("off by hand", answered_minutes_ago=None, enabled=False)
    await _source("another kind of log", answered_minutes_ago=300, log_format="handheld_telemetry")
    async with async_session() as db:
        found = await floor_page.log_sources_of(db, CC)
    assert sorted(found, key=lambda source: source.every_seconds) == [
        LogSource(NOW - timedelta(minutes=1), 10.0),
        LogSource(NOW - timedelta(minutes=26), settings.ssh_log_fetcher_poll_seconds)]


async def test_a_source_its_breaker_switched_off_still_counts_so_a_dead_feed_is_seen():
    await _source("tripped", answered_minutes_ago=90, enabled=False, tripped=True)
    async with async_session() as db:
        assert await floor_page.log_sources_of(db, CC) == [
            LogSource(NOW - timedelta(minutes=90), settings.ssh_log_fetcher_poll_seconds)]


async def test_a_sweep_writes_the_pulse_of_each_drawn_site(monkeypatch):
    await _store(_pick(2))
    await _source("one", answered_minutes_ago=1, every=10)
    await _source("two", answered_minutes_ago=26)
    mirror = InMemoryMirrorWriter()
    began = datetime.now(timezone.utc)

    tracker = ChangeTracker(max_age_seconds=1800)
    assert await floor_page.sweep_once(mirror, floors=FLOORS, only=[CC], tracker=tracker) == [f"{CC}:AAA"]

    pulse = _pulse_of(mirror)
    assert {key: pulse[key] for key in ("log_sources", "log_read_at", "log_read_every")} == {
        "log_sources": 2, "log_read_at": (NOW - timedelta(minutes=26)).isoformat(), "log_read_every": 60.0}
    # the floor was worked out just now, by the clock of the pass, not by the night that was read
    assert began <= datetime.fromisoformat(pulse["built_at"]) <= datetime.now(timezone.utc)


async def test_the_pulse_is_written_with_every_pass_but_at_most_once_per_gap(monkeypatch):
    monkeypatch.setattr(settings, "teams_floor_pulse_seconds", 30.0)
    mirror, tracker = InMemoryMirrorWriter(), ChangeTracker(max_age_seconds=1800)
    sources = [LogSource(NOW - timedelta(seconds=5), 10.0)]
    write = lambda seconds: floor_page.write_pulse(  # noqa: E731
        mirror, tracker, CC, ALPHA, "701", sources, at=NOW + timedelta(seconds=seconds))

    assert await write(0) is True
    assert await write(10) is False, "a pass ten seconds later waits its turn"
    # nothing about the log changed, and still it is written: a quiet floor is looked at all the same
    assert await write(31) is True
    assert _pulse_of(mirror)["built_at"] == (NOW + timedelta(seconds=31)).isoformat()
    assert mirror.put_count == 2


async def test_a_round_that_wrote_only_the_pulse_stays_out_of_the_journal(monkeypatch, caplog):
    monkeypatch.setattr(settings, "teams_floor_pulse_seconds", 0.0)
    await _store(_pick(2))
    mirror, tracker = InMemoryMirrorWriter(), ChangeTracker(max_age_seconds=1800)
    sweep = lambda: floor_page.sweep_once(mirror, floors=FLOORS, only=[CC], tracker=tracker)  # noqa: E731
    rounds = lambda: [record for record in caplog.records  # noqa: E731
                      if record.getMessage().startswith("teams.floor_round")]

    with caplog.at_level(logging.INFO, logger=floor_page.logger.name):
        await sweep()
        assert len(rounds()) == 1, "the first round wrote the floor's rows"
        written = mirror.put_count
        await sweep()
        assert mirror.put_count == written + 1, "the second wrote the pulse and nothing else"
        assert len(rounds()) == 1


async def test_a_site_whose_floor_could_not_be_worked_out_gets_no_pulse(monkeypatch):
    async def broken(*_args, **_kwargs):
        raise RuntimeError("the read failed")

    monkeypatch.setattr(floor_page, "compute", broken)
    mirror = InMemoryMirrorWriter()
    assert await floor_page.sweep_once(mirror, floors=FLOORS, only=[CC]) == []
    assert _pulse_of(mirror) is None
