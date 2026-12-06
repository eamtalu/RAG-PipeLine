"""The WMS companies of a data space: discovered from its rows, decided by an Admin (chunk 278).

A data space (`customers.customer_code`) is live or test by its stored environment; a test space
is offered to the Admins of the live space it is linked to (`customers.test_of`). Every company
the rows carry is recorded as "not configured"; an Admin enables, disables and names it with the
command `company_set`. A live space has one enabled company. No company number is special here.
This stage changes nobody's reads: it records, lists and audits. Used by
app/services/teams/commands.py and the consumer's sweep.
"""

from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.config.database import async_session
from app.persistence.models.customer import Customer, LogSpaceEnvironment, LogSpaceKind
from app.persistence.models.log_transaction import LogTransaction
from app.persistence.models.tenant_company import DISABLED, ENABLED, NOT_CONFIGURED, TenantCompany
from app.services.access import audit
from app.services.access.authorization import records
from app.services.teams.command_outcome import CommandOutcome, Refused
from app.services.teams.contracts import QuestionJob
from app.services.teams.mirror import (ChangeTracker, MirrorWriter,
                                       build_mirror_writer_from_settings, envelope,
                                       write_if_changed)

logger = logging.getLogger(__name__)

KINDS = ("company_set",)
ROW_TYPE = "companies"
#: How far back the rows are read for the companies and warehouses a space carries.
SEEN_DAYS = 30
#: The most methods listed for the calls that name no company.
MAX_METHODS = 10
#: The states an Admin may set; "not_configured" is only ever the state of a company nobody decided.
SETTABLE = (ENABLED, DISABLED)
_COMPANY = re.compile(r"^[A-Za-z0-9]{1,16}$")
_STATE_WORD = {ENABLED: "enabled", DISABLED: "disabled"}


async def seen(db: AsyncSession, customer_code: str, *, now: datetime,
               days: int = SEEN_DAYS) -> dict[str, dict]:
    """The companies on a space's recent calls, each with its warehouses and how many calls.

    (3 calls at 701/AAA and 701/BBB, 2 with no company) -> {"701": {"warehouses": ["AAA", "BBB"],
    "calls": 3}} ; a call that names no company is no company's
    """
    since = now - timedelta(days=days)
    rows = (await db.execute(
        select(LogTransaction.company, LogTransaction.warehouse, func.count())
        .where(LogTransaction.customer_code == customer_code, LogTransaction.started_at >= since,
               LogTransaction.company.isnot(None))
        .group_by(LogTransaction.company, LogTransaction.warehouse))).all()
    found: dict[str, dict] = {}
    for company, warehouse, count in rows:
        entry = found.setdefault(company, {"warehouses": set(), "calls": 0})
        entry["calls"] += int(count)
        if warehouse:
            entry["warehouses"].add(warehouse)
    return {company: {"warehouses": sorted(entry["warehouses"]), "calls": entry["calls"]}
            for company, entry in found.items()}


async def discover(db: AsyncSession, customer_code: str, *, now: datetime | None = None,
                   found: dict[str, dict] | None = None) -> int:
    """Record every company the space's recent calls carry; how many were seen. Does not commit.

    (701 seen for the first time) -> a "not configured" row ; (seen again) -> only its last-seen
    time moves, so a state or a name an Admin set is never touched
    """
    now = now or datetime.now(timezone.utc)
    found = found if found is not None else await seen(db, customer_code, now=now)
    if not found:
        return 0
    insert = pg_insert(TenantCompany).values([
        {"customer_code": customer_code, "company": company, "state": NOT_CONFIGURED,
         "first_seen_at": now, "last_seen_at": now, "created_at": now}
        for company in sorted(found)])
    await db.execute(insert.on_conflict_do_update(
        index_elements=["customer_code", "company"], set_={"last_seen_at": now}))
    return len(found)


async def census(db: AsyncSession, customer_code: str) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """The enabled companies of a data space, and every company recorded for it.

    (701 enabled, 702 not configured) -> (("701",), ("701", "702")) ; (nothing recorded) -> ((), ())
    """
    rows = (await db.execute(
        select(TenantCompany.company, TenantCompany.state)
        .where(TenantCompany.customer_code == customer_code)
        .order_by(TenantCompany.company))).all()
    return (tuple(company for company, state in rows if state == ENABLED),
            tuple(company for company, _ in rows))


async def _space_block(db: AsyncSession, space: Customer, *, now: datetime) -> dict:
    """One data space with its recorded companies, each with what the recent calls show.

    (LIVE with 701 seen at AAA) -> {"code", "name", "environment", "companies": [{company, name,
    state, warehouses, calls, first_seen_at, last_seen_at, last_tested_at}]}
    """
    found = await seen(db, space.customer_code, now=now)
    rows = (await db.execute(select(TenantCompany).where(
        TenantCompany.customer_code == space.customer_code)
        .order_by(TenantCompany.company))).scalars().all()
    return {
        "code": space.customer_code,
        "name": space.display_name or space.name or space.customer_code,
        "environment": space.environment.value if space.environment else None,
        "companies": [{
            "company": row.company, "name": row.name, "state": row.state,
            "warehouses": found.get(row.company, {}).get("warehouses", []),
            "calls": found.get(row.company, {}).get("calls", 0),
            "first_seen_at": row.first_seen_at.isoformat(),
            "last_seen_at": row.last_seen_at.isoformat(),
            # step 90: when someone last chose it as a test company, for the switch's "Last used"
            "last_tested_at": row.last_tested_at.isoformat() if row.last_tested_at else None,
        } for row in rows],
    }


async def _not_assigned(db: AsyncSession, customer_code: str, *, now: datetime) -> dict:
    """The space's recent calls that name no company, by method, so nothing is silently guessed.

    (2 CheckOperator calls with no company) -> {"calls": 2, "by_method": [{"method":
    "CheckOperator", "calls": 2}], "days": 30}
    """
    since = now - timedelta(days=SEEN_DAYS)
    calls = func.count().label("calls")
    rows = (await db.execute(
        select(LogTransaction.method, calls)
        .where(LogTransaction.customer_code == customer_code, LogTransaction.started_at >= since,
               LogTransaction.company.is_(None))
        .group_by(LogTransaction.method).order_by(calls.desc(), LogTransaction.method))).all()
    return {"calls": sum(int(count) for _method, count in rows),
            "by_method": [{"method": method or "(no method)", "calls": int(count)}
                          for method, count in rows[:MAX_METHODS]],
            "days": SEEN_DAYS}


async def overview(db: AsyncSession, customer_code: str, *, now: datetime | None = None) -> dict:
    """What the Companies section draws for one data space and the test spaces linked to it.

    -> {"space": {code, name, environment}, "companies": [...], "live_company": "701" | None,
        "proposed_live": "701" | None, "test_spaces": [{code, name, companies}],
        "not_assigned": {calls, by_method, days}}
    """
    now = now or datetime.now(timezone.utc)
    space = (await db.execute(select(Customer).where(
        Customer.customer_code == customer_code))).scalar_one()
    own = await _space_block(db, space, now=now)
    enabled = [c["company"] for c in own["companies"] if c["state"] == ENABLED]
    # A proposal only where it cannot be wrong: one company, and nobody decided anything yet
    undecided = [c["company"] for c in own["companies"] if c["state"] == NOT_CONFIGURED]
    is_obvious = len(own["companies"]) == 1 and len(undecided) == 1
    linked = (await db.execute(select(Customer).where(
        Customer.test_of == customer_code, Customer.environment == LogSpaceEnvironment.test)
        .order_by(Customer.customer_code))).scalars().all()
    return {
        "space": {k: own[k] for k in ("code", "name", "environment")},
        "companies": own["companies"],
        "live_company": enabled[0] if enabled else None,
        "proposed_live": undecided[0] if is_obvious and not enabled else None,
        "test_spaces": [{k: block[k] for k in ("code", "name", "companies")}
                        for block in [await _space_block(db, t, now=now) for t in linked]],
        "not_assigned": await _not_assigned(db, customer_code, now=now),
    }


async def validate_link(db: AsyncSession, customer_code: str, test_of: str) -> None:
    """Refuse a link that is not from a permanent test space to a permanent live space.

    (tmp-test -> tmp-live) -> None ; (a live space -> anything) -> ValueError "only a test space"
    ; (-> a test space, or itself) -> ValueError "must be a live space" ; (-> unknown) -> ValueError
    """
    spaces = {c.customer_code: c for c in (await db.execute(select(Customer).where(
        Customer.customer_code.in_([customer_code, test_of])))).scalars()}
    source, target = spaces.get(customer_code), spaces.get(test_of)
    if source is None or target is None:
        raise ValueError(f"unknown log space {test_of if target is None else customer_code!r}")
    if source.kind != LogSpaceKind.permanent or source.environment != LogSpaceEnvironment.test:
        raise ValueError("only a test space (permanent, environment test) can be linked")
    if (target.kind != LogSpaceKind.permanent or target.environment != LogSpaceEnvironment.live
            or target.customer_code == source.customer_code):
        raise ValueError("the space it is linked to must be a live space (permanent, "
                         "environment live)")


async def run(job: QuestionJob, *, session_factory=None, mirror: MirrorWriter | None = None,
              now: datetime | None = None) -> CommandOutcome:
    """Run one company command for the job's sender; the line the page shows.

    (701 enabled by an Admin) -> "Company 701 enabled" ; (by an Ops manager) -> Refused ; (a
    second company in a live space without `confirm`) -> Refused
    """
    command = job.command
    if command is None or command.kind not in KINDS:
        raise ValueError("the job carries no company command")
    now = now or datetime.now(timezone.utc)
    payload = dict(command.payload)
    async with (session_factory or async_session)() as db:
        # Step 1: The sender's own record in the job's space decides, so a forged job cannot
        # change what a whole data space will be limited to
        record = await records.access_record_for(db, job.customer_code, job.sender_object_id)
        if record is None or not record.is_active:
            raise Refused("you have no active access record")
        if record.role_code != "admin":
            raise Refused("only an Admin may enable, disable or name a company")
        try:
            action, text = await _set_company(db, job.customer_code, payload, actor=record.object_id,
                                              now=now)
        except ValueError as exc:
            raise Refused(str(exc)) from None
        # Step 2: One audit line in the Admin's own space, where their Audit tab reads it
        await audit.record_event(
            db, job.customer_code, actor_object_id=record.object_id, actor_name=job.sender_name,
            action=action, decision="allowed", subject_kind="company",
            subject_id=str(payload.get("company") or ""), request_id=job.job_id,
            text=f"{job.sender_name or record.object_id}: {text}", detail=payload, at=now)
        await db.commit()
        # Step 3: Mirror at once, so the Admin sees the change
        writer = mirror if mirror is not None else build_mirror_writer_from_settings()
        if writer is not None:
            try:
                await mirror_customer(db, writer, job.customer_code, now=now)
            except Exception:
                logger.warning("company row of %s not mirrored after %s", job.customer_code,
                               command.kind, exc_info=True)
    return CommandOutcome(text)


async def _target_space(db: AsyncSession, own_code: str, wanted: str | None) -> Customer:
    """The space a command is about: the sender's own, or a test space linked to it.

    (None) -> own ; ("tmp-test" linked to own) -> tmp-test ; (any other) -> ValueError
    """
    own = (await db.execute(select(Customer).where(Customer.customer_code == own_code))).scalar_one()
    if not wanted or wanted == own_code:
        return own
    target = (await db.execute(select(Customer).where(
        Customer.customer_code == wanted))).scalar_one_or_none()
    if (target is None or target.test_of != own_code
            or target.environment != LogSpaceEnvironment.test):
        raise ValueError(f"{wanted} is not a test space of {own.display_name or own_code}")
    return target


async def _set_company(db: AsyncSession, own_code: str, payload: dict, *, actor: str,
                       now: datetime) -> tuple[str, str]:
    """Enable, disable or name one company; the audit action and the line.

    (701 enabled "Main") -> ("companies.company_enabled", "Company 701 enabled · Main")
    ; (702 enabled while 701 is the live company, confirm "702") ->
    ("companies.live_company_changed", "Live company changed from 701 to 702")
    """
    # Step 1: Only a company the data really carries, in a space the sender may decide for
    space = await _target_space(db, own_code, str(payload.get("space") or "").strip() or None)
    company = str(payload.get("company") or "").strip()
    if not _COMPANY.match(company):
        raise ValueError("a company is the number the WMS sends, for example 915")
    row = await db.get(TenantCompany, (space.customer_code, company))
    if row is None:
        raise ValueError(f"company {company} has not been seen in the data of "
                         f"{space.display_name or space.customer_code}")
    state = payload.get("state")
    if state is not None and state not in SETTABLE:
        raise ValueError("a company is enabled or disabled")
    if state is None and payload.get("name") is None:
        raise ValueError("say whether the company is enabled or disabled, or give it a name")
    if payload.get("name") is not None:
        name = str(payload["name"]).strip()
        if len(name) > 64:
            raise ValueError("a company's name has at most 64 characters")
        row.name = name or None
    row.reviewed_by, row.reviewed_at = actor, now
    label = f" · {row.name}" if row.name else ""
    if state is None:
        return "companies.company_named", f"Company {company} named{label}"
    # Step 2: A live space reads one company, so enabling another replaces it, and only when the
    # Admin typed the new number again
    if (state == ENABLED and row.state != ENABLED
            and space.environment == LogSpaceEnvironment.live):
        current = (await db.execute(select(TenantCompany).where(
            TenantCompany.customer_code == space.customer_code, TenantCompany.state == ENABLED,
            TenantCompany.company != company))).scalars().all()
        if current:
            if str(payload.get("confirm") or "").strip() != company:
                raise ValueError(f"company {current[0].company} is the live company; to change "
                                 "it, type the new number again")
            for other in current:
                other.state, other.reviewed_by, other.reviewed_at = DISABLED, actor, now
            row.state = ENABLED
            return ("companies.live_company_changed",
                    f"Live company changed from {current[0].company} to {company}")
    row.state = state
    return f"companies.company_{_STATE_WORD[state]}", f"Company {company} {_STATE_WORD[state]}{label}"


async def mirror_customer(db: AsyncSession, writer: MirrorWriter, customer_code: str, *,
                          tracker: ChangeTracker | None = None,
                          now: datetime | None = None) -> int:
    """Write the Admin tab's Companies row of one data space; rows written.

    (after a company was enabled) -> 1 ; (nothing changed, with a tracker) -> 0
    """
    now = now or datetime.now(timezone.utc)
    row = envelope(ROW_TYPE, customer_code, as_of=now.isoformat(), now=now.timestamp(),
                   payload=await overview(db, customer_code, now=now))
    return int(await write_if_changed(writer, tracker, row, now=now.timestamp()))


async def sweep_once(writer: MirrorWriter, *, only: list[str] | None = None,
                     tracker: ChangeTracker | None = None, session_factory=None,
                     now: datetime | None = None) -> dict[str, int]:
    """Discover the companies of every bound data space and of the test spaces linked to it,
    then write each bound space's Companies row; rows written per space.

    The companies come from the data, which moves without any command, so the consumer runs
    this now and then, beside the Sites sweep.
    """
    from app.persistence.repositories.teams_repository import TeamsBindingRepository

    now = now or datetime.now(timezone.utc)
    written: dict[str, int] = {}
    async with (session_factory or async_session)() as db:
        codes = list(only) if only is not None else sorted(
            {b.customer_code for b in await TeamsBindingRepository(db).list_all() if b.enabled})
        for code in codes:
            try:
                linked = (await db.execute(select(Customer.customer_code).where(
                    Customer.test_of == code))).scalars().all()
                for space in (code, *linked):
                    await discover(db, space, now=now)
                await db.commit()
                written[code] = await mirror_customer(db, writer, code, tracker=tracker, now=now)
            except Exception:
                await db.rollback()
                logger.exception("company row for %s not written", code)
    return written
