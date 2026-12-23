"""Chunk 369: the web app reads handheld telemetry - a day of events, newest first.

The first reader of the telemetry tables. The web app has no sign-in, so the route limits by
what the request names: the data space, the day, and the site chosen in the DATA card.

- A day is the customer's local day; the list is newest first and comes in pages.
- Filters: person, handheld, hour, and "failed only" (a failed call or a crash).
- A chosen site keeps the events of that site. A line written before sign-in carries no site;
  it follows its session, so a crash on the sign-in screen is not lost from the site's list.
- The company cannot limit this list: the telemetry log carries none.
- Totals are counted only when asked for.
"""
from datetime import date

import pytest
from fastapi import HTTPException
from sqlalchemy import delete

from app.api import deps
from app.api.v1 import handheld as handheld_api
from app.config.database import async_session
from app.persistence.models.customer import Customer
from app.persistence.repositories.site_repository import SiteRepository
from app.services.source_ingestion.handheld_telemetry import reading

from tests.test_handheld_telemetry_storage_chunk364 import (  # noqa: F401 - `clean` is a fixture
    CC, SESSION_1, SESSION_2, _app_start, _drain, _event, _queue, clean,
)

DAY = date(2026, 12, 16)


async def _list(**asked) -> dict:
    choice = asked.pop("choice", deps.DataChoice())
    params = {"date": DAY, "limit": 100, "offset": 0, "user": None, "device": None,
              "hour": None, "failed_only": False, "with_total": False, **asked}
    async with async_session() as db:
        return await handheld_api.list_events(customer=CC, db=db, choice=choice, **params)


def _seqs(page: dict) -> list[tuple[str, int]]:
    return [(e["session_id"], e["seq"]) for e in page["events"]]


@pytest.fixture
async def a_day(clean):
    """Two handhelds: DEV0001 with JSMITH at AAA, DEV0002 with KLEE at BBB, and one bad call."""
    await _queue(clean, [
        _app_start(1),
        _event(2), _event(3),
        _event(4, status=500, method="ConfirmPickLine", total_ms=900, failure="http_500"),
        _event(5, event="app.crash", exception="NullPointerException", message="boom"),
        _event(1, session=SESSION_2, device="DEV0002", user="KLEE", warehouse="BBB"),
        _event(2, session=SESSION_2, device="DEV0002", user="KLEE", warehouse="BBB",
               ts="2026-12-16T15:30:00.000Z"),
        _event(3, session=SESSION_2, device="DEV0002", user="KLEE", warehouse="BBB",
               ts="2026-12-17T09:00:00.000Z"),
    ])
    await _drain()
    return clean


# =============================================================== a day, newest first, in pages
async def test_the_list_is_the_days_events_newest_first(a_day):
    page = await _list()

    assert _seqs(page)[0] == (SESSION_2, 2), "15:30 is the latest of the 16th"
    assert (SESSION_2, 3) not in _seqs(page), "the 17th is another day"
    assert len(page["events"]) == 7 and page["has_more"] is False
    first = page["events"][0]
    assert {"id", "device_at", "device_name", "user_name", "warehouse", "event", "api_method",
            "status", "total_ms", "failure", "exception", "is_failed"} <= set(first)


async def test_the_list_comes_in_pages_and_says_when_there_is_more(a_day):
    first = await _list(limit=3)
    second = await _list(limit=3, offset=3)
    last = await _list(limit=3, offset=6)

    assert (len(first["events"]), first["has_more"]) == (3, True)
    assert (len(last["events"]), last["has_more"]) == (1, False)
    seen = _seqs(first) + _seqs(second) + _seqs(last)
    assert len(seen) == len(set(seen)) == 7, "no event twice, none missed"


async def test_the_total_is_counted_only_when_asked_for(a_day):
    assert (await _list())["total"] is None
    assert (await _list(with_total=True, limit=2))["total"] == 7


# =============================================================== the filters
async def test_by_person_by_handheld_and_by_hour(a_day):
    assert {e["user_name"] for e in (await _list(user="KLEE"))["events"]} == {"KLEE"}
    assert {e["device_name"] for e in (await _list(device="DEV0002"))["events"]} == {"DEV0002"}
    assert _seqs(await _list(hour=15)) == [(SESSION_2, 2)]
    assert (await _list(user="NOBODY"))["events"] == []


async def test_failed_only_keeps_failed_calls_and_crashes(a_day):
    page = await _list(failed_only=True)

    assert sorted(e["event"] for e in page["events"]) == ["app.crash", "net.call"]
    assert all(e["is_failed"] for e in page["events"])
    assert [e["is_failed"] for e in (await _list(user="KLEE"))["events"]] == [False, False]


# =============================================================== the site
@pytest.fixture
async def with_sites(a_day):
    """Sites AAA (its own warehouse) and BBB (two companies' BBB); a site needs its customer."""
    async with async_session() as db:
        db.add(Customer(customer_code=CC, timezone="Europe/London"))
        await db.flush()
        repo = SiteRepository(db)
        await repo.upsert(CC, "AAA", "Site A", sort_order=1)
        await repo.upsert(CC, "BBB", "Site B", sort_order=2)
        await repo.set_places(CC, "BBB", [("701", "BBB"), ("702", "BBB")])
        await db.commit()
    yield
    async with async_session() as db:      # the sites go with their customer (cascade)
        await db.execute(delete(Customer).where(Customer.customer_code == CC))
        await db.commit()


async def test_a_chosen_site_keeps_that_sites_events(with_sites):
    b = await _list(choice=deps.DataChoice(site_id="BBB"))
    a = await _list(choice=deps.DataChoice(site_id="AAA"))

    assert {e["device_name"] for e in b["events"]} == {"DEV0002"}
    assert {e["device_name"] for e in a["events"]} == {"DEV0001"}


async def test_a_line_written_before_sign_in_follows_its_session_to_the_site(with_sites):
    """The app start of session 1 names no site; its session is at AAA."""
    a = await _list(choice=deps.DataChoice(site_id="AAA"))

    assert (SESSION_1, 1) in _seqs(a), "the app start belongs with its session"
    assert next(e for e in a["events"] if e["seq"] == 1)["warehouse"] is None


async def test_a_site_the_data_space_does_not_have_lists_nothing(with_sites):
    assert (await _list(choice=deps.DataChoice(site_id="ZZZ")))["events"] == []


async def test_the_company_chosen_does_not_limit_the_list(a_day):
    """The telemetry log carries no company; the list says so instead of pretending."""
    page = await _list(choice=deps.DataChoice(company="702"))

    assert len(page["events"]) == 7
    assert "no company" in page["scope_note"]


# =============================================================== one event
async def test_one_event_is_returned_whole(a_day):
    page = await _list(failed_only=True)
    crash = next(e for e in page["events"] if e["event"] == "app.crash")

    async with async_session() as db:
        whole = await handheld_api.read_event(event_id=crash["id"], customer=CC, db=db)

    assert whole["attrs"]["exception"] == "NullPointerException"
    assert (whole["session_id"], whole["seq"], whole["app_version"]) == (SESSION_1, 5, "0.1.72")


async def test_an_event_of_another_data_space_is_not_found(a_day):
    page = await _list(limit=1)
    async with async_session() as db:
        with pytest.raises(HTTPException) as refused:
            await handheld_api.read_event(event_id=page["events"][0]["id"],
                                          customer="another-space", db=db)
    assert refused.value.status_code == 404


# =============================================================== the day in the customer's zone
def test_a_day_is_the_customers_local_day():
    lo, hi = reading.day_window(date(2026, 7, 1), "Europe/London", None)
    assert (lo.isoformat(), hi.isoformat()) == (
        "2026-06-30T23:00:00+00:00", "2026-07-01T23:00:00+00:00")
    lo, hi = reading.day_window(date(2026, 7, 1), "Europe/London", 15)
    assert (lo.isoformat(), hi.isoformat()) == (
        "2026-07-01T14:00:00+00:00", "2026-07-01T15:00:00+00:00")


# =============================================================== the query plan, and the switch
async def test_a_days_list_is_read_through_the_time_index(a_day):
    from sqlalchemy import select, text
    from app.persistence.models.handheld_telemetry import HandheldEvent

    conds = reading.conditions(CC, window=reading.day_window(DAY, "Europe/London", None),
                               warehouses=None, user=None, device=None, failed_only=False)
    query = (select(HandheldEvent.id).where(*conds)
             .order_by(HandheldEvent.device_at.desc()).limit(101))
    async with async_session() as db:
        await db.execute(text("SET LOCAL enable_seqscan = off"))
        # a table with few rows can make a bitmap scan plus a sort look cheaper, depending on
        # the statistics other tests leave behind; the question is whether the index can give
        # the order, so the bitmap path is ruled out too (flaky in the full run, 23 Dec 2026)
        await db.execute(text("SET LOCAL enable_bitmapscan = off"))
        compiled = query.compile(dialect=db.bind.dialect, compile_kwargs={"literal_binds": True})
        plan = "\n".join((await db.execute(text(f"EXPLAIN {compiled}"))).scalars().all())

    assert "ix_handheld_events_customer_device_at" in plan, plan
    assert "Sort" not in plan, "the index gives the day newest first already:\n" + plan


async def test_the_options_say_whether_the_data_space_has_handheld_logs(a_day):
    from app.api.v1 import data_scope as data_scope_api

    async with async_session() as db:
        assert (await data_scope_api.read_options(customer=CC, db=db))["has_handheld_logs"] is True
        empty = await data_scope_api.read_options(customer="test_chunk369_none", db=db)
    assert empty["has_handheld_logs"] is False
