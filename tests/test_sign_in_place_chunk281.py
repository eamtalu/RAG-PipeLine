"""Chunk 281 (v2 phase 2, stage 2c): a sign-in gets its company and warehouse from the WMS reply.

A sign-in (`CheckOperator`) names no company and no warehouse in its request. The WMS answers a
good sign-in with `HostCompany` and `HostWarehouse`, so the call is tagged with them when it is
written, and `place_source` says where the tag came from. Measured on the server over 30 days:
the reply named both on 556 of 559 good live sign-ins and never disagreed with the next call.
The numbers below are made up on purpose.

Pinned here
-----------
    tagged      a good sign-in takes the place its reply names, marked "wms_reply"
    not tagged  a failed sign-in, a reply that names no company, and any other call's reply
    untouched   a call whose request carries its own company keeps it, with no marker
    cross-check a tagged sign-in whose next call names another place loses its tag and is
                flagged; one whose next call agrees, or that has no next call, keeps it
    backfill    the calls written before are tagged from the reply text that was stored
"""
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import delete, select

from app.config.database import async_session
from app.persistence.models.customer import Customer
from app.persistence.models.job import Job
from app.persistence.models.log_entry import LogEntry, LogEntryType
from app.persistence.models.log_transaction import LogTransaction, LogTransactionStatus
from app.services.mnp_log_ingestion.pipeline import derive_transactions as dt
from app.services.mnp_log_ingestion.pipeline import sign_in_place

CC = "test_c281"
T0 = datetime(2026, 9, 10, 9, 0, tzinfo=timezone.utc)
JOB = uuid.uuid4()
GOOD = ('RESPONSE: {"WarehouseID":1,"HostWarehouse":"AAA","HostCompany":"701","UserName":"UA",'
        '"OperatorID":9}')


def _line(kind, at, n, *, message="x", fields=None, level="INFO", result_status=None):
    return LogEntry(id=uuid.uuid4(), customer_code=CC, job_id=JOB, timestamp=at, source_file="a.log",
                    line_number=n, level=level, raw_body="x", message=message,
                    entry_hash=uuid.uuid4().hex, entry_type=kind, thread="T1", user_ctx="UA",
                    fields=fields or {}, result_status=result_status)


def _call(method: str, reply: str | None, *, params: dict | None = None, failed: bool = False) -> dict:
    builder = dt._TxnBuilder()
    builder.add(_line(LogEntryType.request, T0, 1,
                      fields={"url": f"/api/{method}", "params": {"MethodName": method, "User": "UA",
                                                                  **(params or {})}}))
    if failed:
        builder.add(_line(LogEntryType.error, T0 + timedelta(seconds=1), 2, message="Invalid operator"))
    if reply is not None:
        builder.add(_line(LogEntryType.response, T0 + timedelta(seconds=1), 3, message=reply))
    return builder.compute()


# --- when the call is written --------------------------------------------------------------------

def test_a_good_sign_in_takes_the_place_its_reply_names():
    values = _call("CheckOperator", GOOD)
    assert (values["company"], values["warehouse"], values["place_source"]) == ("701", "AAA", "wms_reply")
    # the request summary still says what the request said: no warehouse
    assert "WHLO" not in values["request_summary"]


def test_a_failed_sign_in_has_no_place():
    values = _call("CheckOperator", GOOD, failed=True)
    assert values["status"] is LogTransactionStatus.error
    assert (values["company"], values["warehouse"], values["place_source"]) == (None, None, None)


def test_a_reply_that_names_no_company_tags_nothing():
    values = _call("CheckOperator", 'RESPONSE: {"HostWarehouse":"AAA","HostCompany":""}')
    assert (values["company"], values["warehouse"], values["place_source"]) == (None, None, None)
    assert _call("CheckOperator", None)["place_source"] is None


def test_only_a_sign_in_is_tagged_from_a_reply():
    values = _call("GetAccessToken", GOOD)
    assert (values["company"], values["warehouse"], values["place_source"]) == (None, None, None)


def test_a_call_that_names_its_own_company_keeps_it_unmarked():
    values = _call("Pick", GOOD, params={"Company": "702", "Warehouse": "BBB"})
    assert (values["company"], values["warehouse"], values["place_source"]) == ("702", "BBB", None)


# --- the cross-check and the backfill -------------------------------------------------------------

async def _wipe() -> None:
    async with async_session() as s:
        for model in (LogTransaction, Job):
            await s.execute(delete(model).where(model.customer_code == CC))
        await s.execute(delete(Customer).where(Customer.customer_code == CC))
        await s.commit()


@pytest.fixture
async def space():
    await _wipe()
    async with async_session() as s:
        s.add(Customer(customer_code=CC))
        job = Job(customer_code=CC, filename="c281.log", document_type="transaction_log",
                  storage_key=f"{CC}/{uuid.uuid4().hex}/c281.log", status="completed")
        s.add(job)
        await s.commit()

    async def add(tag, method, at, *, user="UA", device="D1", company=None, warehouse=None,
                  source=None, reply=None, status=LogTransactionStatus.success) -> None:
        async with async_session() as s2:
            s2.add(LogTransaction(customer_code=CC, job_id=job.id, reqid=tag, method=method,
                                  user_name=user, device_name=device, company=company,
                                  warehouse=warehouse, place_source=source, started_at=at,
                                  ended_at=at, date=at.date(), status=status, sealed=True,
                                  response_summary=reply))
            await s2.commit()

    yield add
    await _wipe()


async def _places() -> dict[str, tuple]:
    async with async_session() as s:
        rows = (await s.execute(select(LogTransaction).where(LogTransaction.customer_code == CC))).scalars()
        return {r.reqid: (r.company, r.warehouse, r.place_source) for r in rows}


@pytest.mark.asyncio
async def test_the_next_call_confirms_or_flags_a_tagged_sign_in(space):
    sec = lambda n: T0 + timedelta(seconds=n)  # noqa: E731
    tagged = dict(company="701", warehouse="AAA", source="wms_reply")
    # agrees: the same person on the same handheld, two seconds later, at the same place
    await space("ok", "CheckOperator", sec(0), **tagged)
    await space("ok-next", "GetAllReasonCodes", sec(2), company="701", warehouse="AAA")
    # disagrees: the next call names another company
    await space("bad", "CheckOperator", sec(100), device="D2", **tagged)
    await space("bad-next", "GetAllReasonCodes", sec(102), device="D2", company="702", warehouse="AAA")
    # no following call within two minutes: the reply stands
    await space("alone", "CheckOperator", sec(200), device="D3", **tagged)
    await space("late", "Pick", sec(200 + 500), device="D3", company="702", warehouse="AAA")
    # another person's call on the same handheld is not this sign-in's next call
    await space("other", "CheckOperator", sec(300), device="D4", **tagged)
    await space("other-next", "Pick", sec(301), user="UB", device="D4", company="702", warehouse="AAA")
    # a later sign-in on the handheld ends the first one's reach
    await space("first", "CheckOperator", sec(400), device="D5", **tagged)
    await space("second", "CheckOperator", sec(410), device="D5", company="702", warehouse="AAA",
                source="wms_reply")
    await space("second-next", "Pick", sec(412), device="D5", company="702", warehouse="AAA")
    async with async_session() as db:
        flagged = await sign_in_place.cross_check(db, CC, since=T0 - timedelta(hours=1),
                                                  until=T0 + timedelta(hours=1))
        await db.commit()
    places = await _places()
    assert flagged == 1
    assert places["bad"] == (None, None, "conflict")
    for kept in ("ok", "alone", "other", "first"):
        assert places[kept] == ("701", "AAA", "wms_reply"), kept
    assert places["second"] == ("702", "AAA", "wms_reply")
    # a second pass finds nothing new
    async with async_session() as db:
        assert await sign_in_place.cross_check(db, CC, since=T0 - timedelta(hours=1),
                                               until=T0 + timedelta(hours=1)) == 0


@pytest.mark.asyncio
async def test_the_calls_written_before_are_tagged_from_their_stored_reply(space):
    reply = GOOD.removeprefix("RESPONSE: ")
    await space("old-good", "CheckOperator", T0, reply=reply, status=LogTransactionStatus.soft)
    await space("old-failed", "CheckOperator", T0, device="D2", reply=reply,
                status=LogTransactionStatus.error)
    await space("old-none", "CheckOperator", T0, device="D3", reply='{"Message":"x"}')
    await space("old-token", "GetAccessToken", T0, device="D4", reply=reply)
    await space("old-pick", "Pick", T0, device="D5", company="702", warehouse="BBB", reply=reply)
    async with async_session() as db:
        dry = await sign_in_place.backfill(db, CC, since=T0 - timedelta(days=1), dry_run=True)
        assert dry == 1 and (await _places())["old-good"] == (None, None, None)
        assert await sign_in_place.backfill(db, CC, since=T0 - timedelta(days=1)) == 1
        await db.commit()
    places = await _places()
    assert places["old-good"] == ("701", "AAA", "wms_reply")
    assert places["old-failed"] == places["old-none"] == places["old-token"] == (None, None, None)
    assert places["old-pick"] == ("702", "BBB", None)
    async with async_session() as db:
        assert await sign_in_place.backfill(db, CC, since=T0 - timedelta(days=1)) == 0
