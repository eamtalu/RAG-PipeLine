"""Chunk 367: a session that points at another WMS server than its source usually shows is marked.

Seen on the dev trial: the telemetry folder of the test WMS machine held 595 sessions, 5 of
which pointed at another server, and their request ids were found in the LIVE data space. A
line does not say "live" or "test"; the data space is the folder's. So a few sessions of
another environment can sit in a folder, and a count over that data space would include them.

- A session is marked `is_on_other_server` when its server differs from the one most sessions
  of the same source point at. Nothing is moved and nothing is dropped.
- The mark is recomputed for the whole source whenever a session of it starts, so it does not
  depend on the order in which files arrive, and a replay ends in the same marks.
- A session that names no server is not marked: it says nothing either way.
- Each source is judged by itself.
"""

from sqlalchemy import select, text

from app.config.database import async_session
from app.persistence.models.handheld_telemetry import HandheldSession
from app.services.source_ingestion.handheld_telemetry import retention, storage
from app.settings import settings

from tests.test_handheld_telemetry_access_retention_chunk365 import _start
from tests.test_handheld_telemetry_storage_chunk364 import (  # noqa: F401 - `clean` is a fixture
    CC, _drain, _event, _queue, clean,
)

TEST, LIVE = "http://wms-test:80", "http://wms-live:80"


async def _marks() -> dict[str, tuple[str | None, bool]]:
    """session id -> (its source, whether it is marked)."""
    async with async_session() as s:
        rows = (await s.execute(select(HandheldSession).where(
            HandheldSession.customer_code == CC))).scalars().all()
    return {r.session_id: (r.source_name, r.is_on_other_server) for r in rows}


async def test_the_few_sessions_on_another_server_are_marked_and_the_rest_are_not(clean):
    await _queue(clean, [_start("s-1", TEST), _event(2, session="s-1"),
                         _start("s-2", TEST), _start("s-3", TEST),
                         _start("s-4", LIVE), _event(2, session="s-4")])
    await _drain()

    assert await _marks() == {
        "s-1": ("src-handhelds", False), "s-2": ("src-handhelds", False),
        "s-3": ("src-handhelds", False), "s-4": ("src-handhelds", True)}


async def test_the_marks_do_not_depend_on_which_file_arrived_first(clean):
    """The odd one arrives FIRST and is alone, so for a moment it is the usual server."""
    await _queue(clean, [_start("s-4", LIVE)])
    await _drain()
    assert (await _marks())["s-4"][1] is False, "one session cannot be the odd one out"

    await _queue(clean, [_start("s-1", TEST), _start("s-2", TEST)])
    await _drain()

    marks = await _marks()
    assert (marks["s-1"][1], marks["s-2"][1], marks["s-4"][1]) == (False, False, True), \
        "the earlier session is marked once the source's usual server is known"


async def test_reading_the_same_lines_again_leaves_the_same_marks(clean):
    lines = [_start("s-1", TEST), _start("s-2", TEST), _start("s-4", LIVE)]
    await _queue(clean, lines)
    await _drain()
    first = await _marks()

    await _queue(clean, lines)
    await _drain()

    assert await _marks() == first and first["s-4"][1] is True


async def test_a_session_that_names_no_server_is_not_marked(clean):
    await _queue(clean, [_start("s-1", TEST), _event(1, session="s-9"), _event(2, session="s-9")])
    await _drain()

    assert (await _marks())["s-9"] == ("src-handhelds", False)


async def test_each_source_is_judged_by_itself(clean):
    """What is usual for one folder is not held against the sessions of another."""
    await _queue(clean, [_start("s-1", TEST), _start("s-2", TEST)])
    await _drain()
    async with async_session() as s:      # a second source of the same data space, all live
        await s.execute(text("""
            INSERT INTO handheld_sessions (customer_code, session_id, device_name, server_url,
                source_name, first_event_at, last_event_at, event_count, updated_at)
            SELECT :cc, 'live-' || n, 'DEV9', :live, 'other-handhelds', now(), now(), 1, now()
            FROM generate_series(1, 3) n"""), {"cc": CC, "live": LIVE})
        await storage.flag_sessions_on_other_servers(s, CC, ["other-handhelds", "src-handhelds"])
        await s.commit()

    marks = await _marks()
    assert all(not marked for _source, marked in marks.values()), marks


async def test_when_retention_removes_the_majority_the_mark_follows(clean, monkeypatch):
    monkeypatch.setattr(settings, "handheld_events_retention_days", 60)
    await _queue(clean, [_start("s-1", TEST), _start("s-2", TEST), _start("s-4", LIVE)])
    await _drain()
    assert (await _marks())["s-4"][1] is True
    async with async_session() as s:
        await s.execute(text("UPDATE handheld_events SET ingested_at = now() - interval '61 days' "
                             "WHERE customer_code = :cc AND session_id IN ('s-1', 's-2')"),
                        {"cc": CC})
        await s.commit()

    await retention.prune_once()

    assert await _marks() == {"s-4": ("src-handhelds", False)}, \
        "it is the only session left, so it is the usual server now"


async def test_finding_the_usual_server_of_a_source_reads_an_index(clean):
    await _queue(clean, [_start("s-1", TEST)])
    await _drain()
    async with async_session() as db:
        await db.execute(text("SET LOCAL enable_seqscan = off"))
        plan = "\n".join((await db.execute(
            text("EXPLAIN " + storage.USUAL_SERVER_OF_SOURCE_SQL),
            {"customer_code": CC, "source_name": "src-handhelds"})).scalars().all())

    assert "ix_handheld_sessions_customer_source" in plan, plan
