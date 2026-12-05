"""Writing and reading `analytics_predictions` and `analytics_forecast_series`.

A prediction is keyed by what it is about, how far ahead, and when it is for. Re-running the same
night upserts in place; the next night writes a NEW row for the same target at a shorter horizon.
That is the design, not duplication: it is how "how good were we a week out" can be answered.

Chunk 284: a forecast is made per company. The writers and the scoring read take the `company`
of the run and keep to its rows (None is a whole data space's forecast, and matches only rows
with no company). The page reads take none: a person's session is limited to their company by
the data scope, which is what decides whose forecast a reader sees.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, tzinfo
from decimal import Decimal
from typing import Sequence

from sqlalchemy import Numeric, Row, and_, column, func, or_, select, update, values
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.persistence.models.analytics_forecast import AnalyticsForecastSeries
from app.persistence.models.analytics_ml import AnalyticsPrediction
from app.services.analytics_forecast import series

BATCH = 1000
#: Hard cap on rows one read may return; a window of 365 days at three grains is far below it.
READ_CAP = 2000
#: Where the next scoring page starts: the target instant and id of the last row already read.
ScoreCursor = tuple[datetime, uuid.UUID]


@dataclass(frozen=True)
class PredictionRow:
    metric: str
    grain: str
    subject_kind: str
    subject: str
    horizon: str
    model_version: str
    target_at: datetime
    predicted_at: datetime
    value: Decimal
    p10: Decimal | None
    p90: Decimal | None
    detail: dict = field(default_factory=dict)
    run_id: uuid.UUID | None = None
    #: The warehouse of a site's own row (chunk 295); None on a company-wide row.
    warehouse: str | None = None


@dataclass(frozen=True)
class SeriesRow:
    metric: str
    grain: str
    subject_kind: str
    subject: str
    classification: str
    model: str | None
    backtest_wape: Decimal | None
    history_days: int
    active_days_28d: int
    volume_28d: Decimal
    last_run_id: uuid.UUID | None
    #: The warehouse of a site's own series (chunk 295); None on a company-wide one.
    warehouse: str | None = None


def _chunks(rows: Sequence, size: int):
    for i in range(0, len(rows), size):
        yield rows[i:i + size]


async def upsert(db: AsyncSession, cc: str, rows: Sequence[PredictionRow], *, company: str | None = None) -> int:
    """Insert or replace by the unique key, under the run's company. Returns how many rows were sent.

    (3 rows, company "701") -> 3, and 702's rows for the same subjects are left alone
    """
    for chunk in _chunks(list(rows), BATCH):
        stmt = pg_insert(AnalyticsPrediction).values([{
            "id": uuid.uuid4(), "customer_code": cc, "company": company, "warehouse": r.warehouse,
            "metric": r.metric, "grain": r.grain,
            "subject_kind": r.subject_kind, "subject": r.subject, "horizon": r.horizon,
            "model_version": r.model_version, "target_at": r.target_at, "predicted_at": r.predicted_at,
            "value": r.value, "p10": r.p10, "p90": r.p90, "detail": r.detail, "run_id": r.run_id,
            "created_at": r.predicted_at} for r in chunk])
        stmt = stmt.on_conflict_do_update(
            constraint="uq_analytics_predictions_key",
            set_={"predicted_at": stmt.excluded.predicted_at, "value": stmt.excluded.value,
                  "p10": stmt.excluded.p10, "p90": stmt.excluded.p90, "detail": stmt.excluded.detail,
                  "run_id": stmt.excluded.run_id,
                  # a re-run is a new prediction: whatever it was scored against no longer applies
                  "actual": None, "abs_error": None, "scored_at": None})
        await db.execute(stmt)
    return len(rows)


async def latest_per_target(db: AsyncSession, cc: str, *, metric: str, grain: str, subject_kind: str, subject: str,
                            start: datetime, end: datetime, horizon: str | None = None,
                            limit: int = READ_CAP, warehouse: str | None = None) -> list[AnalyticsPrediction]:
    """One row per target in `[start, end)`: the most recently made prediction, or the one made at
    `horizon` when pinned. Walks `ix_analytics_predictions_read`; no sort over the table. With a
    `warehouse` the rows are that site's own; without one, the company-wide ones (chunk 295)."""
    q = select(AnalyticsPrediction).where(
        AnalyticsPrediction.warehouse.is_not_distinct_from(warehouse),
        AnalyticsPrediction.customer_code == cc, AnalyticsPrediction.metric == metric,
        AnalyticsPrediction.grain == grain, AnalyticsPrediction.subject_kind == subject_kind,
        AnalyticsPrediction.subject == subject, AnalyticsPrediction.target_at >= start,
        AnalyticsPrediction.target_at < end)
    if horizon is not None:
        q = q.where(AnalyticsPrediction.horizon == horizon)
    q = q.distinct(AnalyticsPrediction.target_at).order_by(
        AnalyticsPrediction.target_at, AnalyticsPrediction.predicted_at.desc()).limit(limit)
    return list((await db.execute(q)).scalars().all())


async def latest_for_subjects(db: AsyncSession, cc: str, *, metric: str, grain: str, subject_kind: str,
                              subjects: Sequence[str], start: datetime, end: datetime, horizon: str | None = None,
                              limit: int = READ_CAP, warehouse: str | None = None) -> list[AnalyticsPrediction]:
    """`latest_per_target` for a page of subjects at once (the items list's "next bucket" column)."""
    if not subjects:
        return []
    q = select(AnalyticsPrediction).where(
        AnalyticsPrediction.warehouse.is_not_distinct_from(warehouse),
        AnalyticsPrediction.customer_code == cc, AnalyticsPrediction.metric == metric,
        AnalyticsPrediction.grain == grain, AnalyticsPrediction.subject_kind == subject_kind,
        AnalyticsPrediction.subject.in_(list(subjects)), AnalyticsPrediction.target_at >= start,
        AnalyticsPrediction.target_at < end)
    if horizon is not None:
        q = q.where(AnalyticsPrediction.horizon == horizon)
    q = q.distinct(AnalyticsPrediction.subject, AnalyticsPrediction.target_at).order_by(
        AnalyticsPrediction.subject, AnalyticsPrediction.target_at, AnalyticsPrediction.predicted_at.desc()).limit(limit)
    return list((await db.execute(q)).scalars().all())


async def first_target(db: AsyncSession, cc: str, *, metric: str, grain: str, subject_kind: str,
                       subject: str, warehouse: str | None = None) -> datetime | None:
    """The earliest instant this series has ever been predicted for: when scoring can first happen."""
    return await db.scalar(select(func.min(AnalyticsPrediction.target_at)).where(
        AnalyticsPrediction.warehouse.is_not_distinct_from(warehouse),
        AnalyticsPrediction.customer_code == cc, AnalyticsPrediction.metric == metric,
        AnalyticsPrediction.grain == grain, AnalyticsPrediction.subject_kind == subject_kind,
        AnalyticsPrediction.subject == subject))


def bucket_close(target_at: datetime, grain: str, tz: tzinfo) -> datetime:
    """The instant the bucket starting at `target_at` is over, on the tenant's clock."""
    local = target_at.astimezone(tz)
    if grain == "hour":
        return target_at + timedelta(hours=1)
    _start, end = series.bucket_bounds(local.date(), grain)
    return series.local_midnight(end + timedelta(days=1), tz)


async def scorable_page(db: AsyncSession, cc: str, *, since: datetime, until: datetime, tz: tzinfo,
                        after: ScoreCursor | None, limit: int = 5000, company: str | None = None,
                        ) -> tuple[list[Row], ScoreCursor | None]:
    """One page of one company's predictions whose bucket started at or after `since` and had
    closed by `until`.

    (9 closed rows, limit 4) -> 4 rows + cursor ; 4 rows + cursor ; 1 row + None ;
    (company "701") -> 701's rows only, so they are scored against 701's actuals
    """
    # Step 1: Read only the columns scoring needs, in (target_at, id) order, so that a page is
    # small in memory and the walk along `ix_analytics_predictions_score` never sorts the window.
    P = AnalyticsPrediction
    q = select(P.id, P.metric, P.grain, P.subject_kind, P.subject, P.target_at, P.actual,
               P.scored_at, P.warehouse).where(P.customer_code == cc, P.company.is_not_distinct_from(company),
                                  P.target_at >= since, P.target_at < until)
    if after is not None:
        # Step 2: Start after the last row of the previous page by position, because many
        # predictions share one target instant and an offset would re-read or skip some of them.
        at, pid = after
        q = q.where(P.target_at >= at, or_(P.target_at > at, P.id > pid))
    rows = (await db.execute(q.order_by(P.target_at, P.id).limit(limit))).all()
    # Step 3: Take the cursor from the last row READ, not the last row kept, otherwise a page
    # holding only open buckets would end the walk before the closed ones behind it.
    next_after = (rows[-1].target_at, rows[-1].id) if len(rows) == limit else None
    return [r for r in rows if bucket_close(r.target_at, r.grain, tz) <= until], next_after


async def write_scores(db: AsyncSession, scores: Sequence[tuple[uuid.UUID, Decimal]], *, scored_at: datetime) -> int:
    """Set the actual, the absolute error and the scoring instant on each prediction by id.

    (3 scores) -> 3, in one UPDATE ; (2,500 scores) -> 2,500, in three ; () -> 0, nothing sent
    """
    P = AnalyticsPrediction
    for chunk in _chunks(list(scores), BATCH):
        # One statement per thousand rows: a statement per row took six hours a night and gave a
        # stalled server 47,000 chances to cancel the run (26 Nov 2026).
        new = values(column("id", UUID(as_uuid=True)), column("actual", Numeric(20, 6)),
                     name="new").data(list(chunk))
        await db.execute(update(P).where(P.id == new.c.id).values(
            actual=new.c.actual, abs_error=func.abs(P.value - new.c.actual), scored_at=scored_at,
        ).execution_options(synchronize_session=False))
    return len(scores)


async def upsert_series(db: AsyncSession, cc: str, rows: Sequence[SeriesRow], *, updated_at: datetime,
                        company: str | None = None) -> int:
    for chunk in _chunks(list(rows), BATCH):
        stmt = pg_insert(AnalyticsForecastSeries).values([{
            "id": uuid.uuid4(), "customer_code": cc, "company": company, "warehouse": r.warehouse,
            "metric": r.metric, "grain": r.grain,
            "subject_kind": r.subject_kind, "subject": r.subject, "classification": r.classification,
            "model": r.model, "backtest_wape": r.backtest_wape, "history_days": r.history_days,
            "active_days_28d": r.active_days_28d, "volume_28d": r.volume_28d, "last_run_id": r.last_run_id,
            "updated_at": updated_at} for r in chunk])
        stmt = stmt.on_conflict_do_update(
            constraint="uq_analytics_forecast_series_key",
            set_={c: getattr(stmt.excluded, c) for c in ("classification", "model", "backtest_wape", "history_days",
                                                         "active_days_28d", "volume_28d", "last_run_id", "updated_at")})
        await db.execute(stmt)
    return len(rows)


async def series_page(db: AsyncSession, cc: str, *, metric: str, grain: str, subject_kind: str,
                      after: tuple[Decimal, str] | None, limit: int, q: str | None = None,
                      warehouse: str | None = None) -> list[AnalyticsForecastSeries]:
    """A page of series by recent volume, biggest first, keyset on `(volume_28d DESC, subject)`.
    `limit + 1` rows are returned when more exist, so the caller can say so. With a `warehouse`
    the series are that site's own; without one, the company-wide ones (chunk 295)."""
    stmt = select(AnalyticsForecastSeries).where(
        AnalyticsForecastSeries.warehouse.is_not_distinct_from(warehouse),
        AnalyticsForecastSeries.customer_code == cc, AnalyticsForecastSeries.metric == metric,
        AnalyticsForecastSeries.grain == grain, AnalyticsForecastSeries.subject_kind == subject_kind)
    if q:
        stmt = stmt.where(AnalyticsForecastSeries.subject.ilike(f"{q}%"))
    if after is not None:
        volume, subject = after
        stmt = stmt.where(and_(AnalyticsForecastSeries.volume_28d <= volume,
                               (AnalyticsForecastSeries.volume_28d < volume) | (AnalyticsForecastSeries.subject > subject)))
    stmt = stmt.order_by(AnalyticsForecastSeries.volume_28d.desc(), AnalyticsForecastSeries.subject).limit(limit + 1)
    return list((await db.execute(stmt)).scalars().all())


async def series_one(db: AsyncSession, cc: str, *, metric: str, grain: str, subject_kind: str,
                     subject: str, warehouse: str | None = None) -> AnalyticsForecastSeries | None:
    return await db.scalar(select(AnalyticsForecastSeries).where(
        AnalyticsForecastSeries.warehouse.is_not_distinct_from(warehouse),
        AnalyticsForecastSeries.customer_code == cc, AnalyticsForecastSeries.metric == metric,
        AnalyticsForecastSeries.grain == grain, AnalyticsForecastSeries.subject_kind == subject_kind,
        AnalyticsForecastSeries.subject == subject))
