"""How settled a customer's recent calls are, and keeping the stored share of it right (chunk 303).

`analytics_tenant_state.unsealed_share` answers "is what I have still going to move" for every reader:
Ask's "provisional" stamp, Overview's freshness, the model's analytics tool and the web status card.
It used to be written only by the analytics round, over that round's calls alone, and a round runs
only when new calls arrive; the last round of a quiet day folded the final few calls, all still open,
and the share stayed at 1.00 for the rest of the day (reproduced on live, 5 Dec 2026).

Now the share is the calls of the 24 hours up to the customer's newest call, the newest call being
"now" as the sealer measures it, so uploaded old logs behave. The analytics round writes it, and the
sealer asks for a refresh after it seals; the refresh runs at most once a minute per customer, and
still runs after the last sealing of a quiet day. The first pass after a restart refreshes every
customer once, because the last calls of a quiet day are not due to seal until new logs arrive.
Used by consume.py, the sealer and site_checks.py.
"""

from __future__ import annotations

import logging
import time
from datetime import datetime, timedelta
from decimal import Decimal

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.persistence.models.analytics_tenant_state import AnalyticsTenantState
from app.persistence.models.log_transaction import LogTransaction

logger = logging.getLogger(__name__)

#: The calls the share is taken over: the last day's, up to the newest call.
WINDOW = timedelta(hours=24)
#: The least time between two refreshes of one customer, so a busy day's sealing ticks (every
#: second) do not count the day every second.
REFRESH_EVERY_SECONDS = 60.0

_last_refresh_at: dict[str, float] = {}
_needs_refresh: set[str] = set()
#: Whether this process has marked every known customer once since it started.
_is_started = False


async def counts(db: AsyncSession, customer_code: str, *, since: datetime, until: datetime,
                 warehouse: str | None = None) -> tuple[int, int, datetime | None]:
    """The calls started in [since, until), how many are not sealed, and the oldest of those.

    (BRI, a day of 100 calls with 1 open) -> (100, 1, <its started_at>) ; (no calls) -> (0, 0, None)
    """
    # One indexed range over the partitioned table: only the partitions of the window are read
    query = (select(func.count(), func.count().filter(LogTransaction.sealed.is_(False)),
                    func.min(LogTransaction.started_at).filter(LogTransaction.sealed.is_(False)))
             .where(LogTransaction.customer_code == customer_code, LogTransaction.started_at >= since,
                    LogTransaction.started_at < until))
    if warehouse is not None:
        query = query.where(LogTransaction.warehouse == warehouse)
    total, still_open, oldest = (await db.execute(query)).one()
    return int(total), int(still_open), oldest


async def of_last_day(db: AsyncSession, customer_code: str) -> tuple[Decimal | None, datetime | None]:
    """The share of the day's calls not sealed, up to the newest call, and the oldest open one.

    (2 open of 100 in the day before the newest call) -> (Decimal("0.02000"), <oldest open>) ;
    (a customer with no calls) -> (None, None)
    """
    # Step 1: The newest call is "now", as the sealer measures it, otherwise a customer whose logs
    # arrive in old batches would always have an empty day
    newest = await db.scalar(select(func.max(LogTransaction.started_at))
                             .where(LogTransaction.customer_code == customer_code))
    if newest is None:
        return None, None
    # Step 2: The day up to and including the newest call
    total, still_open, oldest = await counts(db, customer_code, since=newest - WINDOW,
                                             until=newest + timedelta(microseconds=1))
    if total == 0:
        return None, None
    return (Decimal(still_open) / Decimal(total)).quantize(Decimal("0.00001")), oldest


async def refresh(db: AsyncSession, customer_code: str) -> Decimal | None:
    """Rewrite the stored share from the day's calls; the share written, or None without a state row.

    Does NOT commit, and does not bump the revision: the web charts reload on the revision, and calls
    settling change no chart.
    (state row 1.00, the day 1 open of 100) -> Decimal("0.01000") ; (analytics never folded) -> None
    """
    share, oldest = await of_last_day(db, customer_code)
    result = await db.execute(
        update(AnalyticsTenantState).where(AnalyticsTenantState.customer_code == customer_code)
        .values(unsealed_share=share, oldest_unsealed_at=oldest)
        .execution_options(synchronize_session=False))
    return share if (result.rowcount or 0) > 0 else None


def mark_for_refresh(customer_code: str) -> None:
    """Note that a customer's calls changed (the sealer sealed some); refresh_due rewrites its share."""
    _needs_refresh.add(customer_code)


async def refresh_due(session_factory=None, *, clock=time.monotonic) -> list[str]:
    """Refresh every marked customer whose last refresh is a minute old; the codes refreshed.

    Each in its own short transaction; one failure is logged and that customer stays marked for the
    next tick, so the sealing it follows is never undone.
    ({acme marked, refreshed 70 s ago}) -> ["acme"] ; ({acme marked, refreshed 10 s ago}) -> []
    """
    from app.config.database import async_session

    global _is_started
    factory = session_factory or async_session
    # Step 0: Once per process, every customer analytics knows, so a restart corrects a stale share
    # even on a day whose last calls will not seal until new logs arrive
    if not _is_started:
        async with factory() as db:
            known = (await db.execute(select(AnalyticsTenantState.customer_code))).scalars().all()
        _needs_refresh.update(known)
        _is_started = True
    done: list[str] = []
    for code in sorted(_needs_refresh):
        # Step 1: Wait out the minute, but keep the mark, so the last sealing of a quiet day is
        # still followed by a refresh on a later tick
        now = clock()
        if now - _last_refresh_at.get(code, float("-inf")) < REFRESH_EVERY_SECONDS:
            continue
        # Step 2: Rewrite the share in a transaction of its own
        try:
            async with factory() as db:
                await refresh(db, code)
                await db.commit()
        except Exception:
            logger.exception("settledness.refresh_failed customer=%s", code)
            continue
        _last_refresh_at[code] = now
        _needs_refresh.discard(code)
        done.append(code)
    return done
