"""What the edge reads of access control (stage D, step 7): one `user_access` row per person, the
`roles` row (matrix and names), the `users`, `approvals` and `audit` rows for the Admin tab, all
under EYE#<customer>. Rewritten by the consumer's sweep every minute (unchanged rows are skipped
by the change tracker) and at once after a change through the ops API or a command.
Step 43: a pending email invite is an `invite_access` row keyed by the hash of the email, so the
edge can tell a first sign-in it was invited without the table naming anyone.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.persistence.models.access import AuditEvent, TeamsUser, TeamsUserSite
from app.persistence.models.teams_binding import TeamsTenantBinding
from app.services.access import audit
from app.services.access.authorization import matrix as matrix_file
from app.services.access.authorization import records
from app.services.access.authorization import roles
from app.services.access.people import access_requests, approvals, deletion, users, welcome
from app.services.access import inbox
from app.services.teams import signal_release
from app.services.teams.mirror import ChangeTracker, MirrorWriter, envelope, write_if_changed
from app.services.teams.mirror_rows import invite_key
from app.settings import settings

logger = logging.getLogger(__name__)

#: How long after an invite stops being pending its edge row is still removed on every sweep, so a
#: removal that failed once is retried without deleting every closed invite every minute for ever
INVITE_CLEANUP = timedelta(days=1)

AUDIT_ROWS = 100
APPROVAL_ROWS = 50


async def roles_payload(db: AsyncSession, customer_code: str) -> dict:
    """The matrix and the names, as the Admin tab draws them and the role chip reads them."""
    m = matrix_file.load()
    cells = await records.customer_matrix(db, customer_code)
    # the customer's own roles (program step 4): built-in ones under its own names, the ones
    # it added, retired ones marked, each with how many people carry it
    listed = await roles.customer_roles(db, customer_code)
    people = await roles.people_per_role(db, customer_code)
    return {
        "roles": [{"code": r.code, "name": r.name, "active": r.is_active,
                   "built_in": r.is_built_in, "people": people.get(r.code, 0)} for r in listed],
        "capabilities": [{"code": c.code, "name": c.name} for c in m.capabilities],
        "matrix": {
            c.code: {r.code: cells.get((r.code, c.code), "no") for r in listed}
            for c in m.capabilities
        },
    }


async def mirror_customer(db: AsyncSession, mirror: MirrorWriter, customer_code: str, *,
                          tracker: ChangeTracker | None = None, now: datetime | None = None) -> int:
    """Rewrite every access row of one customer; how many rows were written (unchanged skipped).

    ("acme" with 3 users) -> up to 7 rows: 3 user_access, roles, users, approvals, audit
    """
    now = now or datetime.now(timezone.utc)
    as_of, stamp = now.isoformat(), now.timestamp()
    written = 0
    # Step 0: One access mirror per customer at a time, across processes (chunk 275), so a command's
    # mirror and the sweep never write the bell from one moment and Approvals from another
    await db.execute(text("SELECT pg_advisory_xact_lock(hashtext(:k))"), {"k": lock_key(customer_code)})
    # the change of each person whose row this pass writes, for releasing their welcome
    people_written: dict = {}
    # Step 1: One record per person, removed for a deactivated one so the edge locks them out
    # on the next request rather than on the next sweep of a stale row
    people = await users.list_users(db, customer_code)
    records_by_person: dict[str, records.AccessRecord] = {}
    role_names = await roles.role_names(db, customer_code)
    sites_by_user: dict = {}
    for row in (await db.execute(
            select(TeamsUserSite).where(TeamsUserSite.customer_code == customer_code))).scalars():
        sites_by_user.setdefault(row.user_id, []).append(row.site_id)
    for user in people:
        # step 43: a pending invite has no object id, so it has an invite row, not a record
        if user.object_id is None:
            if is_open_invite(user, now):
                env = envelope("invite_access", customer_code,
                               payload=invite_payload(user, sites_by_user, role_names),
                               as_of=as_of, now=stamp, user_id=invite_key(user.email))
                written += int(await write_if_changed(mirror, tracker, env, now=stamp))
                people_written[user.id] = user.updated_at
            elif now - user.updated_at <= INVITE_CLEANUP:
                await mirror.remove(*_key("invite_access", customer_code, invite_key(user.email)))
            continue
        if user.email and user.claimed_at and now - user.claimed_at <= INVITE_CLEANUP:
            await mirror.remove(*_key("invite_access", customer_code, invite_key(user.email)))
        if user.status == "deactivated":
            pk, sk = _key("user_access", customer_code, user.object_id)
            await mirror.remove(pk, sk)
            continue
        record = await records.record_for_user(db, user)
        env = envelope("user_access", customer_code, payload=record.as_payload(), as_of=as_of,
                       now=stamp, user_id=user.object_id)
        written += int(await write_if_changed(mirror, tracker, env, now=stamp))
        people_written[user.id] = user.updated_at
        records_by_person[user.object_id] = record
    # Step 1b: People deleted within a day (chunk 274) lose their rows again, so a removal that
    # failed right after the deletion is retried without retrying every deletion for ever
    present = {u.object_id for u in people if u.object_id} | {u.email for u in people if u.email}
    await _forget_deleted(db, mirror, customer_code, now, present)
    # Step 2: The customer-wide rows the Admin tab lists
    names = await roles.role_names(db, customer_code)
    # what became of each person's welcome bell, for People (chunk 262)
    welcomes = await welcome.latest_by_user(db, customer_code)
    # and who removed the app, so an Admin can re-add it (chunk 263)
    removed = await welcome.app_removed_by_object_id(db, customer_code)
    listing = {"users": [users.user_payload(u, sorted(sites_by_user.get(u.id, [])), names,
                                            welcome=welcomes.get(u.id),
                                            app_removed_at=removed.get(u.object_id or ""))
                         for u in people]}
    pending = await approvals.pending(db, customer_code)
    queue = {"pending": [approvals.approval_payload(a) for a in pending],
             "recent": [approvals.approval_payload(a)
                        for a in await approvals.recent(db, customer_code, limit=APPROVAL_ROWS)]}
    log = {"events": [audit.event_payload(e)
                      for e in await audit.recent_events(db, customer_code, limit=AUDIT_ROWS)]}
    for row_type, payload in (("roles", await roles_payload(db, customer_code)), ("users", listing),
                              ("approvals", queue), ("audit", log)):
        env = envelope(row_type, customer_code, payload=payload, as_of=as_of, now=stamp)
        written += int(await write_if_changed(mirror, tracker, env, now=stamp))
    # Step 3: Each person's newest own access request (chunk 265), for them to read before they
    # have a record; the row expires on its own 14 days after it last changed
    requested = await access_requests.newest_per_requester(
        db, customer_code, since=now - access_requests.EDGE_ROW_WINDOW)
    for object_id, row in requested.items():
        # chunk 328: an approved request with no user behind it (deleted before chunk 328 ended
        # such requests) leaves the edge, otherwise the page waits on "Loading your access..."
        if row.status == "approved" and object_id not in present:
            await mirror.remove(*_key("access_request", customer_code, object_id))
            continue
        env = envelope("access_request", customer_code,
                       payload=access_requests.request_payload(row, names),
                       as_of=as_of, now=stamp, user_id=object_id)
        written += int(await write_if_changed(mirror, tracker, env, now=stamp))
    # Step 4: Each person's in-app bell (chunk 273), from one read of the customer's requests;
    # an empty list is written too, so an item that is no longer true leaves the bell
    facts = await inbox.load_facts(db, customer_code, now=now, pending=pending)
    for object_id, record in records_by_person.items():
        items = await inbox_items(db, customer_code, object_id, record, facts, now=now)
        env = envelope("user_inbox", customer_code, payload={"items": items}, as_of=as_of,
                       now=stamp, user_id=object_id)
        written += int(await write_if_changed(mirror, tracker, env, now=stamp))
    # Step 5: Every row above is written, so the welcomes of the people they hold may ring; the
    # commit also ends the lock of Step 0 (chunk 275)
    await signal_release.release_welcomes(db, customer_code, people_written)
    await db.commit()
    return written


#: What other features add to a person's in-app bell (chunk 298): async functions
#: (db, customer_code, object_id, record=..., now=...) -> [{id, kind, title, line, at, opens}].
#: They register themselves, because this package may not import theirs.
INBOX_SOURCES: list = []


def register_inbox_source(source) -> None:
    """Add a feature's items to every person's in-app bell, once however often it is asked."""
    if source not in INBOX_SOURCES:
        INBOX_SOURCES.append(source)


async def inbox_items(db: AsyncSession, customer_code: str, object_id: str, record, facts, *,
                      now: datetime) -> list[dict]:
    """One person's in-app bell: the access items and what the registered features add, newest
    first, at most `inbox.MAX_ITEMS`.

    (a request waiting, a routine that ran at 07:00) -> [the run, the request], by time
    """
    items = [item.as_payload() for item in inbox.build(facts, object_id, record)]
    for source in INBOX_SOURCES:
        try:
            items += await source(db, customer_code, object_id, record=record, now=now)
        except Exception:  # noqa: BLE001 - one feature's failure must not empty the person's bell
            logger.exception("inbox source %s failed for %s", getattr(source, "__module__", source), object_id)
    return sorted(items, key=lambda item: str(item.get("at") or ""), reverse=True)[:inbox.MAX_ITEMS]


async def mirror_inbox(db: AsyncSession, mirror: MirrorWriter, customer_code: str, object_id: str, *,
                       now: datetime | None = None, tracker: ChangeTracker | None = None) -> bool:
    """Rewrite one person's in-app bell row now, for a feature that has just made something the
    list should show (a routine's result); whether it was written.

    (Sam's routine has just run) -> Sam's `user_inbox` row with "… ran" on top
    """
    now = now or datetime.now(timezone.utc)
    record = await records.access_record_for(db, customer_code, object_id)
    facts = await inbox.load_facts(db, customer_code, now=now)
    items = await inbox_items(db, customer_code, object_id, record, facts, now=now)
    env = envelope("user_inbox", customer_code, payload={"items": items}, as_of=now.isoformat(),
                   now=now.timestamp(), user_id=object_id)
    return await write_if_changed(mirror, tracker, env, now=now.timestamp())


def lock_key(customer_code: str) -> str:
    """The name of the lock one customer's access mirror holds while it writes.

    >>> lock_key("acme")
    'access_mirror:acme'
    """
    return f"access_mirror:{customer_code}"


async def _forget_deleted(db: AsyncSession, mirror: MirrorWriter, customer_code: str,
                          now: datetime, present: set[str]) -> int:
    """Remove the edge rows of each person deleted within a day and not added back; how many.

    (Steve deleted 2 h ago) -> 1, his rows removed again ; (deleted 30 h ago, or added back) -> 0
    """
    subjects = (await db.execute(
        select(AuditEvent.subject_id).where(
            AuditEvent.customer_code == customer_code, AuditEvent.action == "access.user_deleted",
            AuditEvent.at >= now - INVITE_CLEANUP, AuditEvent.subject_id.is_not(None)))).scalars()
    gone = sorted(set(subjects) - present)
    for subject in gone:
        # an invite's subject is its email, a signed-in person's their object id
        is_invite = "@" in subject
        person = deletion.DeletedPerson(subject, None if is_invite else subject,
                                        subject if is_invite else None, (), {})
        await deletion.remove_edge_rows(mirror, customer_code, person)
    return len(gone)


def is_open_invite(user: TeamsUser, now: datetime) -> bool:
    """Whether a user row is an invite the edge should still offer to a first sign-in."""
    return (user.object_id is None and user.status == "pending" and bool(user.email)
            and not users.is_invite_expired(user, now))


def invite_payload(user: TeamsUser, sites_by_user: dict,
                   role_names: dict[str, str] | None = None) -> dict:
    """What the edge learns of an invite: who it is for in words and the role, never the email."""
    return {"display_name": user.display_name, "role": user.role_code,
            "role_name": users._role_name(user.role_code, role_names),
            "all_sites": user.all_sites,
            "site_ids": sorted(sites_by_user.get(user.id, [])),
            "expires_at": (user.created_at + timedelta(days=settings.teams_invite_days)).isoformat()}


def _key(row_type: str, customer_code: str, user_id: str) -> tuple[str, str]:
    from app.services.teams.mirror_rows import KEY_LAYOUT

    return KEY_LAYOUT[row_type].key(customer_code, user_id=user_id)


async def sweep_once(mirror: MirrorWriter, *, tracker: ChangeTracker | None = None,
                     session_factory=None) -> dict[str, int]:
    """Rewrite the access rows of every bound customer; rows written per customer."""
    from app.config.database import async_session

    factory = session_factory or async_session
    written: dict[str, int] = {}
    async with factory() as db:
        codes = sorted({
            row.customer_code for row in (await db.execute(
                select(TeamsTenantBinding).where(TeamsTenantBinding.enabled.is_(True)))).scalars()
        })
        for code in codes:
            try:
                written[code] = await mirror_customer(db, mirror, code, tracker=tracker)
                await db.commit()  # the matrix seed, if any
            except Exception:
                logger.exception("access mirror failed for %s", code)
                # end the failed pass, so its lock (chunk 275) is not held into the next customer
                await db.rollback()
    return written


def users_of(db_users: list[TeamsUser]) -> list[str]:
    return [u.object_id for u in db_users if u.object_id]
