"""Chunk 303: the stored "how settled" share is the last day's, and it follows the sealer.

Reproduced on live, 5 Dec 2026. `analytics_tenant_state.unsealed_share` was written only by the
analytics round, over that round's calls alone, and a round runs only when new calls arrive. The last
round of a quiet Saturday (11:20) folded the final few calls, all still open at that moment, so the
share read 1.00 for the rest of the day: Ask stamped answers "provisional" and every Overview row said
"0% of handheld calls sealed", while 26 of the day's 6,870 calls were open (0.4%).

Pinned here
-----------
    the share     the calls of the 24 hours up to the customer's newest call, and the share not sealed;
                  the newest call is "now", as the sealer measures it, so uploaded old logs behave
    the writers   the analytics round writes that share, not its own round's; the sealer rewrites it
                  right after it seals, in its own transaction, so a failed refresh never undoes sealing
    the readers   Ask's stamp, Overview's freshness, the model's tool and the web status all read the
                  same row and say "settled" once the calls are settled
    the web       the status still reads one row, and its ETag changes when the share changes
"""

import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from sqlalchemy import delete, select, update
from starlette.responses import Response

from app.api.v1 import analytics as api
from app.config.database import async_session
from app.persistence.models.analytics_fact import AnalyticsFact, AnalyticsFactLedger
from app.persistence.models.analytics_pending_window import AnalyticsPendingWindow
from app.persistence.models.analytics_quality_issue import AnalyticsQualityIssue
from app.persistence.models.analytics_tenant_state import AnalyticsTenantState
from app.persistence.models.job import Job
from app.persistence.models.log_transaction import LogTransaction, LogTransactionStatus
from app.services.analytics import consume as n3
from app.services.analytics import settledness
from app.services.log_agent import analytics_tools
from app.services.mnp_log_ingestion.pipeline import sealer
from app.services.teams.freshness import freshness_for

CC = "settled-probe"
T0 = datetime(2026, 8, 10, 12, 0, tzinfo=timezone.utc)


async def _wipe():
    async with async_session() as db:
        for model in (AnalyticsFact, AnalyticsFactLedger, AnalyticsQualityIssue, AnalyticsPendingWindow,
                      AnalyticsTenantState, LogTransaction):
            await db.execute(delete(model).where(model.customer_code == CC))
        await db.execute(delete(Job).where(Job.customer_code == CC))
        await db.commit()


@pytest.fixture(autouse=True)
async def clean():
    # the once-a-minute memory is per process; each test starts with none, and as if past the first
    # pass after a restart, which would refresh every customer of the shared test database
    settledness._last_refresh_at.clear()
    settledness._needs_refresh.clear()
    settledness._is_started = True
    await _wipe()
    yield
    await _wipe()
    settledness._last_refresh_at.clear()
    settledness._needs_refresh.clear()


async def _plant(calls: list[tuple[datetime, bool]], *, ticket: tuple[datetime, datetime] | None = None):
    """Commit calls (when, sealed) the way ingestion would, and optionally a ticket for a round."""
    async with async_session() as db:
        job = Job(customer_code=CC, filename="t.log", document_type="transaction_log",
                  storage_key=f"{CC}/{uuid.uuid4().hex}/t.log", status="completed")
        db.add(job)
        await db.flush()
        for at, is_sealed in calls:
            db.add(LogTransaction(
                customer_code=CC, job_id=job.id, sealed=is_sealed, started_at=at, ended_at=at, date=at.date(),
                duration_ms=100, method="ConfirmPickLine", transaction_name="Pick", transaction_type="002001",
                status=LogTransactionStatus.success, item_number="101978", user_name="EDA", warehouse="BRI",
                attributes={"QuantityPicked": "10.0"}))
        if ticket:
            db.add(AnalyticsPendingWindow(customer_code=CC, range_start=ticket[0], range_end=ticket[1]))
        await db.commit()


async def _stale_state(share: str = "1", revision: int = 5) -> None:
    async with async_session() as db:
        db.add(AnalyticsTenantState(id=uuid.uuid4(), customer_code=CC, unsealed_share=Decimal(share),
                                    oldest_unsealed_at=T0, analytics_watermark=T0, source_watermark=T0,
                                    revision=revision, updated_at=T0))
        await db.commit()


async def _state() -> AnalyticsTenantState | None:
    async with async_session() as db:
        return (await db.execute(select(AnalyticsTenantState).where(
            AnalyticsTenantState.customer_code == CC))).scalar_one_or_none()


def _day(sealed: int, still_open: int) -> list[tuple[datetime, bool]]:
    """Calls spread over the morning before T0: the open ones first, the newest at T0."""
    total = sealed + still_open
    return [(T0 - timedelta(minutes=5 * (total - 1 - i)), i >= still_open) for i in range(total)]


# ==================================================== 1. the share


async def test_the_share_is_the_day_up_to_the_newest_call_and_nothing_older():
    # 2 open of 100 in the day; 50 open calls from the day before do not count
    await _plant(_day(sealed=98, still_open=2) + [(T0 - timedelta(hours=30, minutes=i), False) for i in range(50)])
    async with async_session() as db:
        share, oldest = await settledness.of_last_day(db, CC)
    assert share == Decimal("0.02000")
    assert oldest == T0 - timedelta(minutes=5 * 99)


async def test_a_customer_without_calls_has_no_share():
    async with async_session() as db:
        assert await settledness.of_last_day(db, CC) == (None, None)


async def test_refresh_rewrites_the_share_and_leaves_the_revision():
    await _stale_state(revision=5)
    await _plant(_day(sealed=99, still_open=1))
    async with async_session() as db:
        assert await settledness.refresh(db, CC) == Decimal("0.01000")
        await db.commit()
    state = await _state()
    # the revision is what the web charts reload on; settling calls changes no chart
    assert (Decimal(state.unsealed_share), state.revision) == (Decimal("0.01000"), 5)


async def test_refresh_creates_no_state_for_a_customer_analytics_never_folded():
    await _plant(_day(sealed=9, still_open=1))
    async with async_session() as db:
        assert await settledness.refresh(db, CC) is None
        await db.commit()
    assert await _state() is None


# ==================================================== 2. the writers


async def test_the_round_writes_the_days_share_not_its_own_rounds():
    # 96 settled calls earlier in the day, outside the round's ticket; the round folds 4 open ones
    early = [(T0 - timedelta(hours=10, minutes=i), True) for i in range(96)]
    await _plant(early)
    await _plant([(T0 - timedelta(minutes=i), False) for i in range(4)],
                 ticket=(T0 - timedelta(hours=1), T0 + timedelta(hours=1)))
    await n3.consume_tenant(CC)
    state = await _state()
    # the round alone would have said 4 of 4 (1.00)
    assert Decimal(state.unsealed_share) == Decimal("0.04000")


async def test_the_sealer_rewrites_the_share_right_after_it_seals(monkeypatch):
    await _stale_state()
    await _plant(_day(sealed=0, still_open=100))

    async def seal_all(db, customer_code):
        result = await db.execute(update(LogTransaction).where(LogTransaction.customer_code == customer_code)
                                  .values(sealed=True))
        return result.rowcount

    async def only_ours(db, limit=None):
        return [CC]

    monkeypatch.setattr(sealer, "seal_customer", seal_all)
    monkeypatch.setattr(sealer, "customers_needing_seal", only_ours)
    stats = await sealer.seal_due()
    assert stats["sealed"] == 100 and stats["failed"] == 0
    assert Decimal((await _state()).unsealed_share) == Decimal("0")


async def test_a_failed_refresh_never_undoes_the_sealing(monkeypatch):
    await _stale_state()
    await _plant(_day(sealed=0, still_open=10))

    async def seal_all(db, customer_code):
        result = await db.execute(update(LogTransaction).where(LogTransaction.customer_code == customer_code)
                                  .values(sealed=True))
        return result.rowcount

    async def only_ours(db, limit=None):
        return [CC]

    async def broken(db, customer_code):
        raise RuntimeError("state row locked")

    monkeypatch.setattr(sealer, "seal_customer", seal_all)
    monkeypatch.setattr(sealer, "customers_needing_seal", only_ours)
    monkeypatch.setattr(settledness, "refresh", broken)
    stats = await sealer.seal_due()
    assert stats["sealed"] == 10 and stats["failed"] == 0
    async with async_session() as db:
        open_left = (await db.execute(select(LogTransaction).where(
            LogTransaction.customer_code == CC, LogTransaction.sealed.is_(False)))).scalars().all()
    assert open_left == []


# ==================================================== 3. the four readers, on a refreshed row


@pytest.fixture
async def settled_day():
    # the stale row of 5 Dec (1.00), then the day as it really is: 1 open of 100
    await _stale_state()
    await _plant(_day(sealed=99, still_open=1))
    async with async_session() as db:
        await settledness.refresh(db, CC)
        await db.commit()


async def test_overview_and_asks_stamp_say_settled(settled_day):
    async with async_session() as db:
        fresh = await freshness_for(db, CC, threshold=Decimal("0.20"))
    assert fresh.provisional is False and fresh.as_dict()["text"] == ""
    from app import teams_question_steps

    assert (await teams_question_steps.read_freshness(CC))["provisional"] is False


async def test_the_models_tool_no_longer_says_provisional_over_a_settled_day(settled_day):
    async with async_session() as db:
        out = await analytics_tools.explain_freshness(db, {}, CC)
    assert out["freshness"]["unsealed_share"] == "0.01000"
    assert "0% of" not in out["verdict"]


async def test_the_web_status_shows_the_days_share_and_a_new_etag_when_it_moves(settled_day):
    first = Response()
    async with async_session() as db:
        body = await api.analytics_status(first, customer=CC, db=db)
    assert body["freshness"]["unsealed_share"] == "0.01000"
    # the calls settle: the share moves while the revision does not
    async with async_session() as db:
        await db.execute(update(LogTransaction).where(LogTransaction.customer_code == CC).values(sealed=True))
        await settledness.refresh(db, CC)
        await db.commit()
    second = Response()
    async with async_session() as db:
        body = await api.analytics_status(second, customer=CC, db=db)
    assert body["freshness"]["unsealed_share"] == "0.00000"
    assert first.headers["ETag"] != second.headers["ETag"]


async def test_a_busy_sealer_refreshes_once_a_minute_and_the_last_sealing_is_still_followed():
    await _stale_state()
    await _plant(_day(sealed=99, still_open=1))
    settledness.mark_for_refresh(CC)
    assert await settledness.refresh_due(clock=lambda: 100.0) == [CC]
    # the sealer seals again ten seconds later: no count yet, but the customer stays marked
    settledness.mark_for_refresh(CC)
    assert await settledness.refresh_due(clock=lambda: 110.0) == []
    assert CC in settledness._needs_refresh
    # a later tick, with nothing new sealed, still brings the share up to date
    async with async_session() as db:
        await db.execute(update(LogTransaction).where(LogTransaction.customer_code == CC).values(sealed=True))
        await db.commit()
    assert await settledness.refresh_due(clock=lambda: 161.0) == [CC]
    assert Decimal((await _state()).unsealed_share) == Decimal("0")
    assert CC not in settledness._needs_refresh


async def test_the_first_sealer_pass_after_a_restart_refreshes_every_customer_once(monkeypatch):
    # 5 Dec 2026, found before the restart: the last calls of a quiet day are never due to seal (the
    # sealer waits 15 minutes past the newest log line), so without new logs nothing would be sealed,
    # nothing marked, and the stale 1.00 would stay until the next working day
    await _stale_state()
    await _plant(_day(sealed=99, still_open=1))

    async def nothing_due(db, limit=None):
        return []

    monkeypatch.setattr(sealer, "customers_needing_seal", nothing_due)
    monkeypatch.setattr(settledness, "_is_started", False)
    await sealer.seal_due()
    assert Decimal((await _state()).unsealed_share) == Decimal("0.01000")
    # later passes with nothing sealed leave it alone
    async with async_session() as db:
        await db.execute(update(AnalyticsTenantState).where(AnalyticsTenantState.customer_code == CC)
                         .values(unsealed_share=Decimal("0.5")))
        await db.commit()
    await sealer.seal_due()
    assert Decimal((await _state()).unsealed_share) == Decimal("0.5")
