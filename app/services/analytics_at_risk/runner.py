"""One tenant, one pass: read the board, judge it, write it, close what has departed.

Two phases, each in its own short session (CLAUDE.md rule 6). The write phase holds the tenant's
advisory lock so the worker's minute pass and a manual `/evaluate` cannot interleave their upserts.
A failure is written to the tenant's state row and returned, never raised: the loop must go on to
the other tenants.

`profile_tenant` is the daily pass: it learns each route's rhythm from the closed rows and stamps
the state row, so the worker knows the day is done.
"""

from __future__ import annotations

import logging
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import text

from app.config.database import async_session
from app.persistence.repositories.customer_repository import get_customer_timezone
from app.services import access, scoped_data
from app.services.analytics_at_risk import (RULE_VERSION, board_store, delivery_store, profile_store, settings_store,
                                            state_store)
from app.settings import settings

logger = logging.getLogger(__name__)

LOCK_PREFIX = "analytics-at-risk:"


async def _lock(db, cc: str) -> None:
    await db.execute(text("SELECT pg_advisory_xact_lock(hashtext(:k))"), {"k": LOCK_PREFIX + cc})


async def _fail(cc: str, exc: Exception) -> dict:
    message = f"{type(exc).__name__}: {exc}"
    try:
        async with async_session() as db:
            await state_store.touch(db, cc, last_error=message)
            await db.commit()
    except Exception:  # the state row is the epitaph; failing to write it must not hide the first error
        logger.exception("At-risk: could not record the failure for %s", cc)
    return {"status": "failed", "error": message}


async def companies_to_evaluate(db, cc: str) -> list[str | None]:
    """The companies of a data space whose board is evaluated, each on its own (chunk 290).

    (701 enabled) -> ["701"] ; (no company recorded for the space) -> [None], its one board
    without a company ; (companies recorded, none enabled) -> [], because nobody could read it
    """
    enabled, recorded = await access.company_census(db, cc)
    if enabled:
        return list(enabled)
    return [] if recorded else [None]


def _board_session(cc: str, company: str | None):
    """The session a pass reads its board through: limited to the company, or open for a space
    that has none.

    ("acme", "701") -> a session that returns 701's settled rows only ; ("acme", None) -> a plain one
    """
    if company is None:
        return async_session()
    return scoped_data.open_session(async_session, scoped_data.DataScope(cc, all_sites=True, company=company))


async def evaluate_tenant(cc: str, *, now: datetime | None = None) -> dict:
    """Evaluate one tenant's board as of `now`, one enabled company at a time. Returns the pass's
    counts, or `skipped` when the tenant has switched the feature off, or `failed` with the error
    also written to the state row.

    ("acme", 701 enabled) -> 701's deliveries judged, another company's left alone
    """
    now = now or datetime.now(timezone.utc)
    try:
        # Step 1: Read the settings, the norms and the companies once, because they are the
        # same for every company's pass and none of them is a table a limited session may read
        async with async_session() as db:
            tz = ZoneInfo(await get_customer_timezone(db, cc))
            cfg = await settings_store.effective(db, cc)
            if not cfg.enabled:
                return {"status": "skipped", "reason": "disabled in settings"}
            profiles = await profile_store.latest(db, cc)
            companies = await companies_to_evaluate(db, cc)
        # A route whose history holds any loaded delivery has a loading step, whatever the last 36 hours show.
        routes_that_load = {route for route, p in profiles.items() if (p.loaded_sample or 0) > 0}
        clock_for = profile_store.clock_for(profiles, cfg, tz)
        # Step 2: Read each company's board through a session limited to it, so a delivery
        # number two companies share becomes two states and never one blended delivery
        boards: list[tuple[str | None, board_store.BoardRead]] = []
        for company in companies:
            async with _board_session(cc, company) as db:
                boards.append((company, await board_store.read_states(
                    db, cc, now=now, tz=tz, settlement_name=settings.analytics_at_risk_settlement,
                    pick_settlement=settings.analytics_at_risk_pick_settlement,
                    lookup_name=settings.analytics_at_risk_pick_line_lookup,
                    lookback_hours=settings.analytics_at_risk_board_lookback_hours,
                    facts_cap=settings.analytics_at_risk_facts_cap, routes_that_load=routes_that_load)))
        # Step 3: Write every company's rows under one lock, then close what has departed for
        # all of them, because a row left open by a company no longer enabled must still close
        stats = delivery_store.ApplyStats()
        latest = {(s.company, s.delivery_number): s for _, board in boards for s in board.states}
        async with async_session() as db:
            await _lock(db, cc)
            for company, board in boards:
                stats = stats + await delivery_store.apply(db, cc, board.states, now=now, tz=tz, clock_for=clock_for,
                                                           rule_version=RULE_VERSION, company=company)
            closed = await delivery_store.close_due(db, cc, latest, now=now, grace=timedelta(minutes=cfg.close_grace_min), tz=tz,
                                                    warn_before=timedelta(minutes=cfg.warn_before_min),
                                                    gone_after=timedelta(minutes=cfg.gone_after_min))
            swept = await delivery_store.sweep(db, cc, now=now)
            open_rows = len(await delivery_store.open_rows(db, cc))
            await state_store.touch(db, cc, last_evaluated_at=now, open_rows=open_rows, last_error=None)
            await db.commit()
        overflow = any(board.overflow for _, board in boards)
        if overflow:
            logger.warning("At-risk %s: the facts read hit its cap of %d rows; packages or loads may be missing",
                           cc, settings.analytics_at_risk_facts_cap)
        return {"status": "completed", **stats.as_dict(), "closed": closed, "swept": swept, "open_rows": open_rows,
                "overflow": overflow,
                "unreadable_departures": sum(board.unreadable_departures for _, board in boards)}
    except Exception as exc:
        logger.exception("At-risk evaluation for %s failed", cc)
        return await _fail(cc, exc)


async def profile_tenant(cc: str, *, as_of: date, now: datetime | None = None) -> dict:
    """Learn every route's rhythm from the closed rows ending on `as_of`, and stamp the state row."""
    now = now or datetime.now(timezone.utc)
    try:
        async with async_session() as db:
            tz = ZoneInfo(await get_customer_timezone(db, cc))
            cfg = await settings_store.effective(db, cc)
        async with async_session() as db:
            await _lock(db, cc)
            rows = await profile_store.compute(db, cc, as_of=as_of, settings=cfg, rule_version=RULE_VERSION, now=now, tz=tz)
            await state_store.touch(db, cc, last_profiled_date=as_of)
            await db.commit()
        return {"status": "completed", "as_of": as_of.isoformat(), "routes": len(rows)}
    except Exception as exc:
        logger.exception("At-risk profile for %s as of %s failed", cc, as_of)
        return await _fail(cc, exc)
