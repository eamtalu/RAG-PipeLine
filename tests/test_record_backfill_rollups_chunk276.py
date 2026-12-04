"""Chunk 276: a record backfill builds its roll-ups by itself, without a manual refold.

Found live on 4 Dec 2026 while reviving `units-observed-by-item` on tmp-live: switching `expand` on
and approving the fields backfilled 498,496 record rows over 9 days, but only 2 of those days got
roll-ups (30 Nov held 2,862 units instead of 285,493). `_expand_records` reported each touched hour
as the transaction's exact event time (10:37:12), while the fold only rebuilds an hour whose start
is in the dirty set (`hour_of(...) in hours`), so every hour not starting on :00:00 was skipped.

Chunk 79's backfill test never saw it because its transaction starts at exactly 10:00:00. These
start mid-hour, which is what every real transaction does.
"""

from datetime import timedelta
from decimal import Decimal

from sqlalchemy import update

from app.config.database import async_session
from app.persistence.models.analytics_field_registry import AnalyticsFieldRegistry
from app.persistence.models.analytics_rollup import AnalyticsDailyRollup, AnalyticsHourlyRollup
from app.persistence.models.analytics_transaction_registry import AnalyticsTransactionRegistry
from app.services.analytics import consume as n3
from app.services.analytics import rollups as n5
from tests.test_record_fold_chunk79 import (  # noqa: F401  (clean is an autouse fixture)
    T0, _add_metric, _approve, _plant, _rollups, _ticket, clean)

#: A real transaction never starts on the hour; this one starts 37 min 12 s into it.
MID_HOUR = T0 + timedelta(minutes=37, seconds=12)


async def _switch_expand_on() -> None:
    async with async_session() as db:
        await db.execute(update(AnalyticsTransactionRegistry)
                         .where(AnalyticsTransactionRegistry.customer_code == "test_chunk79")
                         .values(expand=True))
        await db.commit()


async def test_an_expand_backfill_of_a_mid_hour_transaction_builds_hourly_and_daily_rollups():
    # Step 1: The window is folded while expand is off, so it holds a fact and no records
    await _approve("rec.STQT", "rec.ITNO")
    def_id = await _add_metric()
    await _plant(expand=False, at=MID_HOUR)
    await n3.consume_tenant("test_chunk79")
    assert await _rollups(AnalyticsHourlyRollup, def_id) == []

    # Step 2: expand goes on and an ordinary ticket re-reads the settled window, with no refold
    await _switch_expand_on()
    await _ticket(at=MID_HOUR)
    await n3.consume_tenant("test_chunk79")

    hourly = await _rollups(AnalyticsHourlyRollup, def_id)
    daily = await _rollups(AnalyticsDailyRollup, def_id)
    assert [(h.bucket_start, h.sum_value) for h in hourly] == [
        (n5.hour_of(MID_HOUR), Decimal("636"))], "the backfill wrote record rows but no hourly roll-up"
    assert [d.sum_value for d in daily] == [Decimal("636")], "no daily roll-up from the backfill"


async def test_approving_a_field_after_records_exist_rebuilds_the_rollups():
    # Step 1: Records are written before anyone approved STQT, so the metric has no value to sum
    await _approve("rec.ITNO")
    def_id = await _add_metric()
    await _plant(expand=True, at=MID_HOUR)
    await n3.consume_tenant("test_chunk79")

    # Step 2: STQT, discovered by that fold, is approved later; the stale rows re-expand through an
    # ordinary ticket
    async with async_session() as db:
        result = await db.execute(update(AnalyticsFieldRegistry)
                                  .where(AnalyticsFieldRegistry.customer_code == "test_chunk79",
                                         AnalyticsFieldRegistry.field == "rec.STQT")
                                  .values(captured=True))
        assert result.rowcount == 1, "the first fold should have discovered rec.STQT"
        await db.commit()
    await _ticket(at=MID_HOUR)
    await n3.consume_tenant("test_chunk79")

    hourly = await _rollups(AnalyticsHourlyRollup, def_id)
    assert [(h.bucket_start, h.sum_value) for h in hourly] == [
        (n5.hour_of(MID_HOUR), Decimal("636"))], "the re-expansion did not rebuild the roll-up"
