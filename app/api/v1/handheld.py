"""Handheld telemetry for the web app: a day of events, newest first, and one event whole.

The first reader of the telemetry tables. The session is the request's plain one: these
tables are not read through the company scope, because the telemetry log carries no company.
What limits a read is the data space, the day, and the site chosen in the web app's DATA card
(`X-Data-Site`), resolved to the warehouses that site stands for.
"""

import uuid
from datetime import date as date_type

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import DataChoice, get_current_customer, get_data_choice, made_choice
from app.config.database import get_session
from app.persistence.models.handheld_telemetry import HandheldEvent
from app.persistence.repositories.site_repository import SiteRepository
from app.services.mnp_log_ingestion.timefmt import active_timezone_name
from app.services.source_ingestion.handheld_telemetry import reading

router = APIRouter(prefix="/logs/handheld", tags=["handheld telemetry"])

#: The columns a list row shows; `attrs` is left out, it can be kilobytes per event.
_LIST_COLUMNS = (
    HandheldEvent.id, HandheldEvent.session_id, HandheldEvent.seq, HandheldEvent.device_at,
    HandheldEvent.device_name, HandheldEvent.user_name, HandheldEvent.warehouse,
    HandheldEvent.event, HandheldEvent.api_method, HandheldEvent.status, HandheldEvent.total_ms,
    HandheldEvent.failure, HandheldEvent.exception, HandheldEvent.app_version,
    HandheldEvent.req_id,
)


def _is_failed(row) -> bool:
    """Whether a list row is a failed call or a crash, by the rule "failed only" filters with."""
    return (row.failure is not None or (row.status is not None and row.status >= 400)
            or row.event == "app.crash")


def _row_out(row) -> dict:
    return {
        "id": str(row.id), "session_id": row.session_id, "seq": row.seq,
        "device_at": row.device_at.isoformat(), "device_name": row.device_name,
        "user_name": row.user_name, "warehouse": row.warehouse, "event": row.event,
        "api_method": row.api_method, "status": row.status, "total_ms": row.total_ms,
        "failure": row.failure, "exception": row.exception, "app_version": row.app_version,
        "req_id": row.req_id, "is_failed": _is_failed(row),
    }


async def _warehouses_of_site(db: AsyncSession, customer: str,
                              site_id: str | None) -> list[str] | None:
    """The warehouses a chosen site stands for; None when no site was chosen (every site).

    (no site) -> None ; ("BBB" with pairs 701/BBB and 702/BBB) -> ["BBB"] ; (a site with no
    pairs) -> its own id ; (not a site of the data space) -> [], which lists nothing
    """
    if not site_id:
        return None
    if site_id not in {site.site_id for site in await SiteRepository(db).list_active(customer)}:
        return []
    pairs = (await SiteRepository(db).places_of(customer, [site_id])).get(site_id)
    return sorted({warehouse for _company, warehouse in pairs}) if pairs else [site_id]


@router.get("/events")
async def list_events(
    customer: str = Depends(get_current_customer),
    db: AsyncSession = Depends(get_session),
    choice: DataChoice = Depends(get_data_choice),
    date: date_type = Query(..., description="YYYY-MM-DD (REQUIRED): the customer's local day."),
    limit: int = Query(default=100, ge=1, le=500, description="page size"),
    offset: int = Query(default=0, ge=0, description="pagination offset"),
    user: str | None = Query(default=None, max_length=64, description="exact user name"),
    device: str | None = Query(default=None, max_length=64, description="exact handheld name"),
    hour: int | None = Query(default=None, ge=0, le=23, description="hour of the day, 0-23"),
    failed_only: bool = Query(default=False, description="failed calls and crashes only"),
    with_total: bool = Query(default=False, description="also count every matching event"),
) -> dict:
    """One page of a day's handheld events, newest first.

    (date=2026-12-16) -> {"events": [...up to 100...], "has_more": bool, "total": None, ...} ;
    (with_total=true) -> the same with "total" counted ; (X-Data-Site: BBB) -> BBB's events.
    The day is the handheld's own clock in the customer's zone, which can run minutes ahead.
    """
    choice = made_choice(choice)
    # Step 1: Turn the chosen site into warehouses, because an event names a warehouse, and
    # stop early for a site the data space does not have rather than list every site.
    warehouses = await _warehouses_of_site(db, customer, choice.site_id)
    conds = reading.conditions(
        customer, window=reading.day_window(date, active_timezone_name(), hour),
        warehouses=warehouses, user=(user or "").strip() or None,
        device=(device or "").strip() or None, failed_only=failed_only)

    # Step 2: Read one row more than the page, so "is there more" needs no count; a count
    # reads every matching row and is done only when the screen asks for the total.
    rows = (await db.execute(
        select(*_LIST_COLUMNS).where(*conds)
        .order_by(HandheldEvent.device_at.desc(), HandheldEvent.session_id,
                  HandheldEvent.seq.desc())
        .limit(limit + 1).offset(offset))).all()
    total = None
    if with_total:
        total = (await db.scalar(
            select(func.count()).select_from(HandheldEvent).where(*conds))) or 0

    return {
        "events": [_row_out(row) for row in rows[:limit]],
        "has_more": len(rows) > limit,
        "total": total, "limit": limit, "offset": offset,
        "date": date.isoformat(), "site": choice.site_id,
        "scope_note": reading.NO_COMPANY_NOTE if choice.company else "",
    }


@router.get("/events/{event_id}")
async def read_event(event_id: uuid.UUID, customer: str = Depends(get_current_customer),
                     db: AsyncSession = Depends(get_session)) -> dict:
    """One handheld event with everything the line carried.

    (an id of this data space) -> the row with `attrs` ; (unknown, or another space's) -> 404
    """
    row = (await db.execute(select(HandheldEvent).where(
        HandheldEvent.id == event_id,
        HandheldEvent.customer_code == customer))).scalar_one_or_none()
    if row is None:
        raise HTTPException(404, detail="Handheld event not found")
    return {**_row_out(row), "level": row.level, "event_raw": row.event_raw,
            "device_number": row.device_number, "transaction_name": row.transaction_name,
            "http_method": row.http_method, "path": row.path,
            "server_at": row.server_at.isoformat() if row.server_at else None,
            "ttfb_ms": row.ttfb_ms, "dns_ms": row.dns_ms, "connect_ms": row.connect_ms,
            "req_bytes": row.req_bytes, "resp_bytes": row.resp_bytes,
            "api_error_code": row.api_error_code, "source_name": row.source_name,
            "attrs": row.attrs}
