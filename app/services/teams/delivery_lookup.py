"""Looking up one delivery by its number, for the finder of the Teams Deliveries page (chunk 428).

`delivery_find` {site_id, delivery, days}: reads the settled facts that carry the number, inside
the enabled company and the site, builds the delivery's row (delivery_one.py) and writes it under
the job as `delivery_found`, which the edge reads for the overlay. Whoever may see the site may
look there. It changes nothing in the data, so it writes no audit line. Refused on test data
(commands.DATA_ACTION_PREFIXES). Routed by app/services/teams/commands.py.
"""

from __future__ import annotations

import asyncio
import logging
import re
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config.database import async_session
from app.persistence.models.analytics_fact import AnalyticsFact
from app.persistence.repositories.customer_repository import get_customer_timezone
from app.services import access
from app.services.advisories.agents import stock as stock_agent
from app.services.teams import deliveries_page, delivery_one, photo_store
from app.services.teams.command_outcome import CommandOutcome, Refused
from app.services.teams.contracts import QuestionJob
from app.services.teams.mirror import MirrorWriter, build_mirror_writer_from_settings, envelope
from app.services.teams.sites import ALL_SITES_ID, Site, company_reader, list_sites

logger = logging.getLogger(__name__)

KINDS = ("delivery_find",)
ROW_TYPE = "delivery_found"
#: How far back a person may look; anything else asked for is the first.
DAYS = (10, 30, 90)
#: A delivery number is digits only, so nothing typed can be anything but a number to compare.
NUMBER = re.compile(r"^\d{1,12}$")
#: More facts than any real delivery has; one more is read to know that the read was cut.
MAX_FACTS = 6000


async def facts_of(db: AsyncSession, customer_code: str, site: Site | None, delivery: str,
                   since: datetime) -> tuple[list[dict], bool]:
    """The facts that carry one delivery number since the moment, oldest first, as plain dicts
    with the names `delivery_one` reads, and whether all of them were read.

    ("35130", BRI, 10 days) -> ([{"at": ..., "method": "ConfirmPickLine", "kind": "pick", "order": "900", ...}], True)
    """
    f = AnalyticsFact
    where = [f.customer_code == customer_code, f.delivery_number == delivery, f.method.in_(delivery_one.METHODS),
             f.event_time >= since]
    if site is not None:
        where.append(f.warehouse == site.site_id)
    rows = (await db.execute(
        select(f.event_time, f.method, f.status, f.quantity_classification, f.warehouse, f.company, f.item_number,
               f.from_location, f.quantity, f.user_name,
               *(f.attributes[name].astext for name in delivery_one.ATTRIBUTES.values()))
        .where(*where).order_by(f.event_time).limit(MAX_FACTS + 1))).all()
    names = ("at", "method", "status", "kind", "site_id", "company", "item", "place", "quantity", "user",
             *delivery_one.ATTRIBUTES)
    facts = [dict(zip(names, row)) for row in rows[:MAX_FACTS]]
    for fact in facts:
        fact["quantity"] = deliveries_page._quantity(fact["quantity"])
    return facts, len(rows) <= MAX_FACTS


async def run(job: QuestionJob, *, session_factory=None, mirror: MirrorWriter | None = None,
              now: datetime | None = None) -> CommandOutcome:
    """Look one delivery up for the job's sender and write what was found under the job; the
    line the page shows.

    (supervisor of BRI: 35130) -> "Delivery 35130 found", row JOB#<job>#DELIVERY ;
    (99999) -> "No delivery 99999 in the past 10 days", a row with found False ; (their LON) -> Refused
    """
    command = job.command
    if command is None or command.kind not in KINDS:
        raise ValueError("the job carries no delivery look-up")
    # Step 1: Refuse what is not a number before anything is read, so the look-up can only ever
    # compare a number with the delivery numbers of the logs
    site_id, delivery, days = asked_of(command.payload)
    writer = mirror if mirror is not None else build_mirror_writer_from_settings()
    if writer is None:
        raise Refused("the delivery cannot be shown: the page store is not set up on this server")
    factory = session_factory or async_session
    now = now or datetime.now(timezone.utc)
    started = asyncio.get_running_loop().time()
    async with factory() as db:
        # Step 2: The sender may see the site, otherwise nothing of it is read
        site = await site_for(db, job, site_id)
        tz = ZoneInfo(await get_customer_timezone(db, job.customer_code))
        local_now = now.astimezone(tz)
        # Step 3: Read inside the enabled company and the site, as every page row is, so a
        # look-up can never show another company's delivery
        async with company_reader(db, job.customer_code, site=site, session_factory=factory) as reader:
            facts, is_complete = await facts_of(reader, job.customer_code, site, delivery, local_now - timedelta(days=days))
            holding = delivery_one.sites_holding(facts)
            shown = holding[0] if holding else None
            its_facts = [f for f in facts if f["site_id"] == shown]
            items = {str(f["item"]) for f in its_facts if f["item"]}
            names = await stock_agent.descriptions_of(reader, job.customer_code, items, local_now)
            pairs = {(f["company"], f["item"]) for f in its_facts if f["item"]}
            units = await stock_agent.units_of(
                reader, job.customer_code, [{"company": company, "item": item} for company, item in pairs], local_now)
    row = (await asyncio.to_thread(delivery_one.row_of, delivery, shown, its_facts, names=names, units=units, now=local_now,
                                   tz=tz, late_hours=deliveries_page.LATE_LOAD_HOURS)) if shown else None
    # Step 4: Write what was found under the job, found or not, because the row is the only way
    # the answer reaches the overlay
    # (and say whether its pictures can be fetched: only when a photo store they are kept in is connected)
    stores = {photo_store.account_of(photo["link"]) for photo in (row or {}).get("photos", [])} - {None}
    has_pictures = bool(await photo_store.keys_for(job.customer_code, stores, session_factory=factory))
    found = {
        "available": True, "as_of": local_now.isoformat(), "site_id": shown or site_id, "delivery": delivery, "days": days,
        "timezone": tz.key, "incomplete": not is_complete,
        "capabilities": {**deliveries_page.CAPABILITIES, "pictures": has_pictures},
        "other_sites": holding[1:], **(row or {"found": False})}
    await writer.put(envelope(ROW_TYPE, job.customer_code, job_id=job.job_id, payload=found, as_of=found["as_of"],
                              now=now.timestamp()))
    logger.info("delivery_find.done customer=%s site=%s days=%s found=%s facts=%s seconds=%.2f", job.customer_code,
                site_id, days, row is not None, len(facts), asyncio.get_running_loop().time() - started)
    return CommandOutcome(f"Delivery {delivery} found" if row else f"No delivery {delivery} in the past {days} days")


def asked_of(payload: dict) -> tuple[str, str, int]:
    """The site, the delivery number and the period a command asks for; a number that is not
    digits only is refused here, before anything is read.

    >>> asked_of({"site_id": "BRI", "delivery": " 35130 ", "days": 30}), asked_of({"site_id": "BRI", "delivery": "1", "days": 7})
    (('BRI', '35130', 30), ('BRI', '1', 10))
    """
    delivery = str(payload.get("delivery") or "").strip()
    if not NUMBER.match(delivery):
        raise Refused("a delivery number is digits only, for example 35130")
    return str(payload.get("site_id") or "").strip(), delivery, payload.get("days") if payload.get("days") in DAYS else DAYS[0]


async def site_for(db: AsyncSession, job: QuestionJob, site_id: str) -> Site | None:
    """The site to look in, or None for every site, once the sender is known to see it.

    (supervisor of BRI, "BRI") -> Site BRI ; (the same, "LON") -> Refused ; (Admin, "all") -> None
    """
    record = await access.access_record_for(db, job.customer_code, job.sender_object_id)
    if record is None or not record.is_active:
        raise Refused("you have no active access record")
    if site_id == ALL_SITES_ID:
        if not access.decide(record, "view_all_sites", ALL_SITES_ID).is_allowed:
            raise Refused("you may not look in every site at once; choose one of your sites")
        return None
    site = next((s for s in await list_sites(db, job.customer_code) if s.site_id == site_id), None)
    if site is None:
        raise Refused(f"site {site_id or '(none)'} is not one of this customer's sites")
    if not access.decide(record, "view_own_site", site_id).is_allowed:
        raise Refused(f"{site.name} is not one of your sites")
    return site
