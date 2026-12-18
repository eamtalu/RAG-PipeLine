"""Chunk 366: an app start line that has no handheld name yet is an event, not a refused line.

Seen in real telemetry on the dev trial: the first line of a session is the app start, and on
27 of 594 sessions it was sent with `"device_name": ""` and `"device_number": 0`, because the
app does not know the handheld's name at that moment. Those lines were refused, so the session
lost the WMS server it pointed at, its model and its build.

- A line whose `device_name` is the empty string is stored with no handheld name. The event is
  still `(customer_code, session_id, seq)`; the handheld name was never part of that key.
- A session takes its handheld from its latest line THAT NAMES ONE, so the order in which the
  lines arrive does not matter and a replay ends in the same rows.
- A session none of whose lines names a handheld is kept without one and belongs to no handheld.
- A name that is absent, null or malformed is still refused: only the empty string, which is
  what the app sends, means "not known yet".
"""

import json

from sqlalchemy import text

from app.settings import settings
from app.config.database import async_session
from app.services.source_ingestion.handheld_telemetry import parser, retention

from tests.test_handheld_telemetry_storage_chunk364 import (  # noqa: F401 - `clean` is a fixture
    CC, SESSION_1, SESSION_2, _app_start, _drain, _event, _events, _queue, _rejected, _summaries,
    clean,
)


def _unnamed_app_start(seq: int = 1, **more) -> str:
    """The app start as real handhelds send it before they know their name."""
    return _app_start(seq, device="", **more)


# =============================================================== the parser
def test_an_empty_handheld_name_is_read_as_not_known_yet():
    event = parser.parse_line(_unnamed_app_start(), 1)

    assert isinstance(event, parser.HandheldEvent)
    assert event.device_name is None and event.event == "session.app_start"
    assert (event.session_id, event.seq) == (SESSION_1, 1)


def test_only_the_empty_string_means_not_known_yet():
    line = json.loads(_event(2))
    for odd, reason in ((None, "missing device_name"), (12, "malformed device_name"),
                        (" DEV0001", "malformed device_name"), ("d" * 65, "device_name too long")):
        refused = parser.parse_line(json.dumps({**line, "device_name": odd}), 1)
        assert isinstance(refused, parser.RejectedLine) and refused.reason == reason, odd
    del line["device_name"]
    refused = parser.parse_line(json.dumps(line), 1)
    assert isinstance(refused, parser.RejectedLine) and refused.reason == "missing device_name"


# =============================================================== stored, and the summaries
async def test_a_session_keeps_its_app_start_and_takes_its_handheld_from_a_later_line(clean):
    await _queue(clean, [_unnamed_app_start(1), _event(2), _event(3)])
    await _drain()

    assert await _rejected() == [], "the app start is an event now"
    assert [(e.seq, e.device_name) for e in await _events()] == [
        (1, None), (2, "DEV0001"), (3, "DEV0001")]
    (session,), (device,) = await _summaries()
    assert (session["device_name"], session["event_count"]) == ("DEV0001", 3)
    assert (session["server_url"], session["model"]) == ("http://wms-test:80", "CK67"), \
        "what the app start says is no longer lost"
    assert (device["device_name"], device["session_count"], device["model"]) == (
        "DEV0001", 1, "CK67")


async def test_the_order_in_which_the_lines_arrive_does_not_matter(clean):
    await _queue(clean, [_event(2), _event(3)])
    await _drain()
    await _queue(clean, [_unnamed_app_start(1)])
    await _drain()
    later = await _summaries()

    async with async_session() as s:
        for table in ("handheld_events", "handheld_sessions", "handheld_devices"):
            await s.execute(text(f"DELETE FROM {table} WHERE customer_code = :cc"), {"cc": CC})
        await s.commit()
    await _queue(clean, [_unnamed_app_start(1), _event(2), _event(3)])
    await _drain()

    assert await _summaries() == later
    assert later[0][0]["device_name"] == "DEV0001" and later[0][0]["server_url"]


async def test_a_session_with_no_named_line_is_kept_without_a_handheld(clean):
    await _queue(clean, [_unnamed_app_start(1, session=SESSION_2)])
    await _drain()

    sessions, devices = await _summaries()
    assert [(s["session_id"], s["device_name"], s["event_count"]) for s in sessions] == [
        (SESSION_2, None, 1)]
    assert devices == [], "nobody is a handheld called nothing"

    await _queue(clean, [_event(2, session=SESSION_2, device="DEV0002")])
    await _drain()

    sessions, devices = await _summaries()
    assert sessions[0]["device_name"] == "DEV0002"
    assert [(d["device_name"], d["session_count"]) for d in devices] == [("DEV0002", 1)]


async def test_reading_the_same_lines_again_changes_nothing(clean):
    lines = [_unnamed_app_start(1), _event(2)]
    await _queue(clean, lines)
    await _drain()
    first = (await _summaries(), [(e.seq, e.device_name) for e in await _events()])

    await _queue(clean, lines)
    await _drain()

    assert (await _summaries(), [(e.seq, e.device_name) for e in await _events()]) == first


async def test_retention_removes_a_session_that_never_named_a_handheld(clean, monkeypatch):
    monkeypatch.setattr(settings, "handheld_events_retention_days", 60)
    await _queue(clean, [_unnamed_app_start(1, session=SESSION_2), _event(1), _event(2)])
    await _drain()
    async with async_session() as s:
        await s.execute(text("UPDATE handheld_events SET ingested_at = now() - interval '61 days' "
                             "WHERE customer_code = :cc AND session_id = :sid"),
                        {"cc": CC, "sid": SESSION_2})
        await s.commit()

    pruned = await retention.prune_once()

    assert (pruned["events"], pruned["sessions"], pruned["devices"]) == (1, 1, 0)
    sessions, devices = await _summaries()
    assert [s["session_id"] for s in sessions] == [SESSION_1] and len(devices) == 1
