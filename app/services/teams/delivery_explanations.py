"""Marking a delivery that did not match as explained, from the Teams Deliveries page (chunk 358).

- `delivery_explain` {site_id, delivery, reason, note?}: store or change the reason;
- `delivery_explain_clear` {site_id, delivery}: take it back.

Whoever may act on the board (`run_actions`) marks the deliveries of the sites they hold: a
Supervisor their own, an Ops manager or Admin every site they see. Refused on test data
(commands.DATA_ACTION_PREFIXES). Every change and every refusal is one audit line, and the site's
Deliveries rows are mirrored at once. The page's rows read the reasons through `explanations_of`.
Used by app/services/teams/commands.py and deliveries_page.py.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.config.database import async_session
from app.persistence.models.analytics_fact import AnalyticsFact
from app.persistence.models.delivery_explanation import DeliveryExplanation
from app.persistence.models.tenant_site import TenantSite
from app.services import access
from app.services.scoped_data import company_for
from app.services.teams.command_outcome import CommandOutcome, Refused, receipt
from app.services.teams.contracts import QuestionJob
from app.services.teams.mirror import MirrorWriter, build_mirror_writer_from_settings

logger = logging.getLogger(__name__)

KINDS = ("delivery_explain", "delivery_explain_clear")
#: Marking a delivery is acting on the board, the right the at-risk check already uses.
CAPABILITY = "run_actions"
#: The reasons a person can choose, with the words the page shows.
REASONS = {"damaged_in_transit": "Damaged in transit", "picked_short": "Picked short",
           "customer_refused": "Customer refused", "driver_error": "Driver error", "other": "Other"}
NOTE_CHARS = 300
#: How far back a delivery may have been picked to be marked: the customer page's period and a margin.
RECENT_DAYS = 45


async def explanations_of(customer_code: str, company: str | None, site_id: str | None, *,
                          session_factory=None) -> dict[tuple[str, str], dict]:
    """The stored reasons of one company, by (site, delivery number), for one site or every site.
    Read through a short open session, because the table is app state and not on the data
    registry's list, for exactly the company the caller reads within.

    ("acme", "701", "BRI") -> {("BRI", "35130"): {"reason": "picked_short", "reason_text": "Picked short", ...}}
    """
    where = [DeliveryExplanation.customer_code == customer_code,
             DeliveryExplanation.company.is_(None) if company is None else DeliveryExplanation.company == company]
    if site_id is not None:
        where.append(DeliveryExplanation.site_id == site_id)
    async with (session_factory or async_session)() as db:
        rows = (await db.execute(select(DeliveryExplanation).where(*where).limit(5000))).scalars().all()
    return {(r.site_id, r.delivery_number): {"reason": r.reason, "reason_text": REASONS.get(r.reason, r.reason),
                                             "note": r.note, "by": r.explained_by, "at": r.explained_at.isoformat()}
            for r in rows}


async def run(job: QuestionJob, *, session_factory=None, mirror: MirrorWriter | None = None,
              now: datetime | None = None) -> CommandOutcome:
    """Run one command for the job's sender; the line the page shows.

    (supervisor of BRI: explain 35130, picked_short) -> "Delivery 35130 marked as explained: picked short" ;
    (the same for LON) -> Refused, audited ; (picker) -> Refused
    """
    command = job.command
    if command is None or command.kind not in KINDS:
        raise ValueError("the job carries no delivery command")
    now = now or datetime.now(timezone.utc)
    payload = dict(command.payload)
    site_id = str(payload.get("site_id") or "").strip()
    delivery = str(payload.get("delivery") or "").strip()
    factory = session_factory or async_session
    async with factory() as db:
        try:
            text, detail = await _apply(db, job, command.kind, payload, site_id, delivery, now)
        except Refused as exc:
            # Step 1: A refusal is audited too, so an Admin sees who tried to mark another site's delivery
            await db.rollback()
            await _audit(db, job, command.kind, site_id, delivery, "refused", f"refused: {exc}", {"reason": str(exc)}, now)
            await db.commit()
            raise
        await _audit(db, job, command.kind, site_id, delivery, "allowed", text, detail, now)
        await db.commit()
    # Step 2: Mirror the site's Deliveries rows now, so the page shows the change on its next read;
    # a failure here costs a few minutes until the sweep, never the stored reason
    writer = mirror if mirror is not None else build_mirror_writer_from_settings()
    if writer is not None:
        try:
            from app.services.teams import deliveries_page  # it reads the reasons from this module
            await deliveries_page.mirror_site(writer, job.customer_code, site_id, session_factory=factory)
        except Exception:
            logger.warning("delivery_explain.mirror_failed customer=%s site=%s", job.customer_code, site_id, exc_info=True)
    return CommandOutcome(text, (receipt(text, reference=delivery, now=now),))


async def _apply(db: AsyncSession, job: QuestionJob, kind: str, payload: dict, site_id: str, delivery: str,
                 now: datetime) -> tuple[str, dict]:
    """Check who asks and what for, then store or remove the reason; the line and the audit detail.

    (supervisor of BRI, 35130, "picked_short") -> ("Delivery 35130 marked as explained: picked short", {...})
    """
    # Step 1: The sender may act on the board and holds the site, otherwise nothing is read further
    record = await access.access_record_for(db, job.customer_code, job.sender_object_id)
    if record is None or not record.is_active:
        raise Refused("you have no active access record")
    if not access.decide(record, CAPABILITY).is_allowed:
        raise Refused(f"{record.role_name or record.role_code} may not mark deliveries; "
                      "an Admin sets that under What each role can do")
    site = (await db.execute(select(TenantSite).where(TenantSite.customer_code == job.customer_code,
                                                      TenantSite.site_id == site_id))).scalar_one_or_none()
    if site is None:
        raise Refused(f"site {site_id or '(none)'} is not one of this customer's sites")
    if not access.decide(record, CAPABILITY, site_id).is_allowed:
        raise Refused(f"{site.name} is not one of your sites")
    # Step 2: The delivery must be one this site's company picked lately, because a reason stored
    # for a number nobody picked would explain nothing and sit there for ever
    company = await company_for(db, job.customer_code)
    picked = (await db.execute(select(AnalyticsFact.id).where(
        AnalyticsFact.customer_code == job.customer_code, AnalyticsFact.method == "ConfirmPickLine",
        AnalyticsFact.delivery_number == delivery, AnalyticsFact.warehouse == site_id,
        AnalyticsFact.company.is_(None) if company is None else AnalyticsFact.company == company,
        AnalyticsFact.event_time >= now - timedelta(days=RECENT_DAYS)).limit(1))).first()
    if not delivery or picked is None:
        raise Refused(f"delivery {delivery or '(none)'} is not one of {site.name}'s recent deliveries")
    scope = [DeliveryExplanation.customer_code == job.customer_code, DeliveryExplanation.site_id == site_id,
             DeliveryExplanation.delivery_number == delivery,
             DeliveryExplanation.company.is_(None) if company is None else DeliveryExplanation.company == company]
    if kind == "delivery_explain_clear":
        await db.execute(delete(DeliveryExplanation).where(*scope))
        return f"Delivery {delivery} is no longer marked as explained", {"delivery": delivery}
    # Step 3: One reason per delivery: choosing another replaces it
    reason = str(payload.get("reason") or "")
    if reason not in REASONS:
        raise Refused(f"{reason or '(none)'} is not a reason; choose one of: {', '.join(REASONS.values()).lower()}")
    note = (str(payload.get("note") or "").strip() or None)
    values = {"customer_code": job.customer_code, "company": company, "site_id": site_id, "delivery_number": delivery,
              "reason": reason, "note": note[:NOTE_CHARS] if note else None,
              "explained_by": job.sender_name or job.sender_object_id, "explained_at": now}
    await db.execute(insert(DeliveryExplanation).values(**values).on_conflict_do_update(
        constraint="uq_delivery_explanations_delivery",
        set_={key: values[key] for key in ("reason", "note", "explained_by", "explained_at")}))
    return f"Delivery {delivery} marked as explained: {REASONS[reason].lower()}", {"delivery": delivery, "reason": reason, "note": note}


async def _audit(db: AsyncSession, job: QuestionJob, kind: str, site_id: str, delivery: str, decision: str,
                 text: str, detail: dict, now: datetime) -> None:
    await access.record_audit_event(
        db, job.customer_code, actor_object_id=job.sender_object_id, actor_name=job.sender_name,
        action=kind.replace("delivery_", "delivery.", 1), decision=decision, capability_code=CAPABILITY,
        subject_kind="delivery", subject_id=delivery or "(none)", site_id=site_id or None,
        request_id=job.job_id, text=f"{job.sender_name or job.sender_object_id}: {text}", detail=detail, at=now)
