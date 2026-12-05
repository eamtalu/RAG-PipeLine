"""Giving the forecast rows written before chunk 284 the company they were forecast for.

Until that chunk a forecast was made for a whole data space and its rows named no company. A
row is given a company here only when that is a fact and not a guess: every settled row of the
forecast's settlement in the space names the same one company, so that company is the only one
the forecast can have learned from. A space whose settled rows name two companies, or where
some name none, is left as it is, and its old forecast rows stay without a company.

The predictions are walked by target day, a few days per transaction, so the work can be
stopped and run again and no transaction is long (the table is about 430 MB on the live
server). An old row whose tagged twin already exists (the same night was forecast again after
the deploy) is removed, because the twin is the newer word on the same key. Used by
`scripts/backfill_forecast_company.py`; nothing in the serving path imports this.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import timedelta

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.config.database import SessionFactory

NOT_ONE_COMPANY = "the settled rows of this data space do not all name one company"
NO_HISTORY = "this data space has no settled rows of the forecast's settlement, so there is no one company to give"
#: The columns that, with the customer and the company, make a row's unique key.
_KEYS = {
    "analytics_predictions": ("metric", "grain", "subject_kind", "subject", "horizon", "model_version", "target_at"),
    "analytics_forecast_series": ("metric", "grain", "subject_kind", "subject"),
    "analytics_forecast_accuracy": ("metric", "grain", "subject_kind", "subject", "horizon", "model_version"),
}


@dataclass(slots=True)
class Report:
    """What one fill did, or would do: the company found and the rows that took it per table."""

    company: str | None = None
    reason: str = ""
    runs: int = 0
    series: int = 0
    accuracy: int = 0
    predictions: int = 0
    #: Old rows removed because the same key already existed with the company.
    replaced: int = 0
    batches: int = 0


async def only_company(db: AsyncSession, customer_code: str, settlement: str) -> str | None:
    """The one company every settled row of the settlement names, or None when there is not
    exactly one.

    (all rows name 701) -> "701" ; (701 and 702) -> None ; (701 and some with none) -> None ;
    (no rows) -> None
    """
    found = [company for (company,) in (await db.execute(text(
        "SELECT DISTINCT company FROM analytics_settled_rows "
        "WHERE customer_code = :cc AND settlement = :settlement LIMIT 3"),
        {"cc": customer_code, "settlement": settlement})).all()]
    return found[0] if len(found) == 1 and found[0] else None


def _twin(table: str) -> str:
    """The condition "this untagged row `o` has a twin `n` with the company on the same key"."""
    same = " AND ".join(f"n.{column} = o.{column}" for column in _KEYS[table])
    return (f"EXISTS (SELECT 1 FROM {table} n WHERE n.customer_code = o.customer_code "
            f"AND n.company = :company AND {same})")


async def _fill_table(db: AsyncSession, table: str, params: dict, *, window: str = "",
                      dry_run: bool) -> tuple[int, int]:
    """Tag one table's untagged rows (inside `window`, when given); (rows tagged, rows replaced).

    (40 untagged, 2 of them with a tagged twin) -> (38, 2) ; (dry run) -> (38, 2), nothing written
    """
    untagged = f"o.customer_code = :cc AND o.company IS NULL{window}"
    if dry_run:
        twins = int(await db.scalar(text(
            f"SELECT count(*) FROM {table} o WHERE {untagged} AND {_twin(table)}"), params) or 0)
        total = int(await db.scalar(text(f"SELECT count(*) FROM {table} o WHERE {untagged}"), params) or 0)
        return total - twins, twins
    # Step 1: Remove the old rows whose key already exists with the company, otherwise tagging
    # them would break the unique key
    replaced = (await db.execute(text(f"DELETE FROM {table} o WHERE {untagged} AND {_twin(table)}"), params)).rowcount
    # Step 2: Give the rest the company
    tagged = (await db.execute(text(f"UPDATE {table} o SET company = :company WHERE {untagged}"), params)).rowcount
    return int(tagged or 0), int(replaced or 0)


async def fill(session_factory: SessionFactory, customer_code: str, settlement: str, *, dry_run: bool = False,
               batch_days: int = 7, pause_seconds: float = 0.0) -> Report:
    """Give a data space's untagged forecast rows its one company, when it has exactly one.

    (every settled row names 701) -> Report(company="701", predictions=81410, ...) ;
    (two companies, or rows with none) -> Report(company=None, reason="...do not all name one company")
    """
    report = Report()
    async with session_factory() as db:
        # Step 1: Find the one company, because a space without exactly one gets no tag at all
        report.company = await only_company(db, customer_code, settlement)
        if report.company is None:
            has_history = await db.scalar(text(
                "SELECT 1 FROM analytics_settled_rows WHERE customer_code = :cc AND settlement = :settlement LIMIT 1"),
                {"cc": customer_code, "settlement": settlement})
            report.reason = NOT_ONE_COMPANY if has_history else NO_HISTORY
            return report
        params = {"cc": customer_code, "company": report.company}
        # Step 2: The small tables in one transaction: the runs have no key to collide on
        runs_sql = ("SELECT count(*) FROM analytics_forecast_runs WHERE customer_code = :cc AND company IS NULL"
                    if dry_run else
                    "UPDATE analytics_forecast_runs SET company = :company WHERE customer_code = :cc AND company IS NULL")
        result = await db.execute(text(runs_sql), params)
        report.runs = int(result.scalar() or 0) if dry_run else int(result.rowcount or 0)
        for table, field in (("analytics_forecast_series", "series"), ("analytics_forecast_accuracy", "accuracy")):
            tagged, replaced = await _fill_table(db, table, params, dry_run=dry_run)
            setattr(report, field, tagged)
            report.replaced += replaced
        first, last = (await db.execute(text(
            "SELECT min(target_at), max(target_at) FROM analytics_predictions "
            "WHERE customer_code = :cc AND company IS NULL"), params)).one()
        await db.commit()
    # Step 3: The predictions a few target days at a time, each in its own short transaction, so
    # the work can stop at any batch and no lock or snapshot is held for long
    step = timedelta(days=max(1, batch_days))
    cursor = first
    while cursor is not None and cursor <= last:
        async with session_factory() as db:
            tagged, replaced = await _fill_table(
                db, "analytics_predictions", {**params, "lo": cursor, "hi": cursor + step},
                window=" AND o.target_at >= :lo AND o.target_at < :hi", dry_run=dry_run)
            await db.commit()
        report.predictions += tagged
        report.replaced += replaced
        report.batches += 1
        cursor += step
        if pause_seconds and not dry_run:
            await asyncio.sleep(pause_seconds)
    return report
