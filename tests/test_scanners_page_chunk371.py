"""Chunk 371: the Scanners page's row, read from the handheld telemetry and mirrored.

`site_scanners` holds the last 72 hours of one site (or of every site) as one timeline per scanner
and a summary. The telemetry carries no company, so the row is read by data space and site and
still written under the enabled company's key, as every page row is. A data space with no telemetry
says so, so the page can tell "nothing collected" from "nothing used".
"""
import hashlib
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import delete

from app.config.database import async_session
from app.persistence.models.handheld_telemetry import HandheldEvent, HandheldSession
from app.services.teams import scanners_page
from app.services.teams.mirror import InMemoryMirrorWriter
from app.services.teams.sites import Site
from tests.test_sweeps_company_chunk286 import CC, _enable, clean  # noqa: F401

NOW = datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc)
ALPHA = Site("AAA", "Alpha")


@pytest.fixture(autouse=True)
async def no_handheld_rows_left_behind():
    """The shared wipe leaves the telemetry tables alone, so each test here removes its own."""
    yield
    async with async_session() as db:
        await db.execute(delete(HandheldEvent).where(HandheldEvent.customer_code == CC))
        await db.execute(delete(HandheldSession).where(HandheldSession.customer_code == CC))
        await db.commit()


def _line(device, session, seq, hours_ago, *, event="net.call", user="PICKER1", warehouse="AAA",
          failure=None, status=200) -> HandheldEvent:
    at = NOW - timedelta(hours=hours_ago)
    return HandheldEvent(
        id=uuid.uuid4(), customer_code=CC, session_id=session, seq=seq,
        line_hash=hashlib.sha256(f"{session}{seq}".encode()).hexdigest(), device_at=at, event=event,
        event_raw=event, device_name=device, user_name=user, warehouse=warehouse, failure=failure,
        status=status if event == "net.call" else None, attrs={}, ingested_at=at)


async def _store(*lines: HandheldEvent, sessions: dict[str, str] | None = None) -> None:
    async with async_session() as db:
        db.add_all(lines)
        for session, warehouse in (sessions or {}).items():
            db.add(HandheldSession(customer_code=CC, session_id=session, device_name="DEV1", warehouse=warehouse,
                                   first_event_at=NOW, last_event_at=NOW, event_count=1, updated_at=NOW))
        await db.commit()


async def _row(site=ALPHA) -> dict:
    async with async_session() as db:
        return await scanners_page.compute(db, CC, site, now=NOW)


async def test_the_row_holds_the_sites_scanners_with_their_cut_offs_and_the_summary():
    await _store(
        _line("DEV1", "s1", 1, 10), _line("DEV1", "s1", 2, 9.5, failure="unknown_host", status=0),
        _line("DEV1", "s1", 3, 9.4, failure="timeout", status=0), _line("DEV1", "s1", 4, 9),
        _line("DEV2", "s2", 1, 5, user="KLEE"),
        _line("DEV9", "s9", 1, 5, warehouse="BBB"),
    )
    row = await _row()

    assert row["site_id"] == "AAA" and row["scope"] == "Alpha" and row["has_data"] is True
    assert [s["device"] for s in row["scanners"]] == ["DEV1", "DEV2"], "DEV9 is at another site"
    assert row["scanners"][0]["cuts"][0]["failed"] == 2
    assert row["summary"]["scanners_cut_off"] == 1 and row["summary"]["is_site_wide_outage"] is False
    assert row["window"]["hours"] == 72 and row["window"]["end"] == NOW.isoformat()
    assert row["company_note"].startswith("Handheld logs carry no company")


async def test_a_call_the_wms_answered_with_an_error_is_not_a_cut_off():
    await _store(_line("DEV1", "s1", 1, 3, failure="http_500", status=500))

    assert (await _row())["scanners"][0]["cuts"] == []


async def test_a_line_before_sign_in_follows_its_session_to_the_site():
    await _store(_line("DEV1", "s1", 1, 4, user=None, warehouse=None, event="session.app_start"),
                 _line("DEV1", "s1", 2, 3), sessions={"s1": "AAA"})

    row = await _row()

    assert row["scanners"][0]["on"][0]["from"] == (NOW - timedelta(hours=4)).isoformat()


async def test_lines_older_than_the_window_are_left_out():
    await _store(_line("DEV1", "s1", 1, 80), _line("DEV2", "s2", 1, 1))

    assert [s["device"] for s in (await _row())["scanners"]] == ["DEV2"]
    assert (await _row())["last_activity_at"] == (NOW - timedelta(hours=1)).isoformat()


async def test_the_whole_customer_row_holds_every_site():
    await _store(_line("DEV1", "s1", 1, 2), _line("DEV9", "s9", 1, 2, warehouse="BBB"))

    row = await _row(site=None)

    assert row["site_id"] == "all" and {s["device"] for s in row["scanners"]} == {"DEV1", "DEV9"}


async def test_a_data_space_with_no_telemetry_says_so():
    row = await _row()

    assert row["has_data"] is False and row["scanners"] == [] and row["last_activity_at"] is None


async def test_a_sweep_writes_the_row_for_all_and_each_site_under_the_enabled_company():
    await _store(_line("DEV1", "s1", 1, 2))
    await _enable("701")
    mirror = InMemoryMirrorWriter()

    assert await scanners_page.sweep_once(mirror, only=[CC]) == [CC]
    assert sorted(sk for _pk, sk in mirror.items if sk.startswith("CO#")) == [
        "CO#701#SITE#AAA#SCANNERS", "CO#701#SITE#all#SCANNERS"]


async def test_a_failing_customer_is_skipped_and_reported_not_raised(monkeypatch):
    async def broken(*_args, **_kwargs):
        raise RuntimeError("the read failed")

    monkeypatch.setattr(scanners_page, "compute", broken)
    await _enable("701")

    assert await scanners_page.sweep_once(InMemoryMirrorWriter(), only=[CC]) == []


async def test_an_oversized_row_keeps_the_summary_whole_and_says_what_was_cut(monkeypatch):
    await _store(*[_line(f"DEV{n:02d}", f"s{n}", 1, 2) for n in range(30)])
    monkeypatch.setattr(scanners_page, "MAX_ROW_BYTES", 3000)

    row = await _row()

    assert row["summary"]["scanners_on"] == 30, "the summary counts every scanner"
    assert len(row["scanners"]) < 30 and row["trimmed"] == [f"scanners cut to {len(row['scanners'])}"]
