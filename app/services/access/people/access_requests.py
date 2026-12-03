"""A person's own access request (chunk 265): someone without access asks for sites and a role,
and someone who may create users approves (possibly changed), declines or lets it expire.

A thin layer over the approvals queue: a request is an approval of kind `access_request`, so the
queue, the audit, expiry and approval with changes stay one system. Approving creates the user
(`approvals._apply`). Only people with "Create & edit users" allowed decide (owner, 1 Dec 2026).
Used by the admin commands (send, withdraw, decide) and the access mirror (the edge's row).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.persistence.models.access import AccessApproval
from app.services.access.authorization import records, roles
from app.services.access.authorization.matrix import ALLOWED
from app.services.access.people import approvals, users
from app.services.access.tenancy.bindings import customer_email_domains
from app.services.teams.mirror_rows import email_domain, normalize_email
from app.settings import settings

KIND = "access_request"
#: chunk 270: someone who already has access asks for another role; decided like an access request
ROLE_KIND = "role_request"
#: The request kinds decided by the right to create users, not by the right to approve.
DECIDED_BY_USER_MANAGERS = (KIND, ROLE_KIND)
#: Who may decide: the right to create users, allowed outright (not "with approval").
DECIDING_CAPABILITY = "manage_users"
#: How far back the edge is told about each person's newest request.
EDGE_ROW_WINDOW = timedelta(days=14)


@dataclass(frozen=True)
class Requester:
    """Who asks, as the edge read them from their verified Teams sign-in."""

    object_id: str
    email: str | None
    name: str | None


@dataclass(frozen=True)
class Choice:
    """What they ask for: one role, and some of the customer's sites or all of them."""

    role: str
    site_ids: tuple[str, ...] = ()
    all_sites: bool = False
    reason: str | None = None


async def submit(db: AsyncSession, customer_code: str, requester: Requester, choice: Choice, *,
                 now: datetime) -> AccessApproval:
    """Queue one person's request (audited by the queue); their pending one when they have it.

    (jo@cust.com, supervisor at BRI) -> pending USR-n for 7 days ; (asked again while pending)
    -> the same request ; (outside the domains, already a user, unknown role) -> ValueError
    """
    # Step 1: Only a person of the customer's own domains, without a user, may ask, so a guest
    # or someone at another company never reaches the queue
    email = normalize_email(requester.email)
    if not email or email_domain(email) not in await customer_email_domains(db, customer_code):
        raise ValueError("your email is outside this customer's domains; ask an admin to add you")
    if (await users.get_user(db, customer_code, requester.object_id) is not None
            or await users.get_user_by_email(db, customer_code, email) is not None):
        raise ValueError("you already have an eSmart Eye user")
    pending = await _newest(db, customer_code, requester.object_id, status="pending")
    if pending is not None:
        return pending
    # Step 2: Check the choice against the customer's roles and sites now, because an approver
    # should only ever see a request that can be granted as asked
    if not choice.all_sites and not choice.site_ids:
        raise ValueError("choose at least one site, or all sites")
    await users.validate_change(db, customer_code, users.UserChange(
        role_code=choice.role, site_ids=None if choice.all_sites else tuple(choice.site_ids)))
    # Step 3: Queue it, waiting the days requests are given; the queue writes the audit line
    name = (requester.name or email).strip()
    row = await approvals.request(
        db, customer_code, kind=KIND, requested_by=requester.object_id, requested_by_name=name,
        requested_via="self", title=f"Access: {name}"[:200], detail=choice.reason or None,
        payload={"object_id": requester.object_id, "email": email, "display_name": name,
                 "role": choice.role, "site_ids": [] if choice.all_sites else list(choice.site_ids),
                 "all_sites": choice.all_sites},
        hours=settings.teams_access_request_days * 24, now=now)
    return row


async def withdraw(db: AsyncSession, customer_code: str, requester: Requester, *,
                   now: datetime) -> AccessApproval:
    """Take back one's own pending request; audited by the approvals queue.

    (Jo, USR-14 pending) -> USR-14 withdrawn ; (nothing pending) -> ValueError
    """
    pending = await _newest(db, customer_code, requester.object_id, status="pending")
    if pending is None:
        raise ValueError("you have no pending request")
    return await approvals.withdraw(db, customer_code, pending.reference, by=requester.object_id,
                                    by_name=requester.name, now=now)


async def decide(db: AsyncSession, customer_code: str, reference: str, *,
                 record: records.AccessRecord | None, approve: bool, changes: dict | None = None,
                 note: str | None = None, now: datetime) -> AccessApproval:
    """Approve (possibly changed) or decline one access or role request, as someone who may create
    users.

    (Ada, admin, approve with role shift_lead) -> approved, the user created as a shift lead ;
    (Sue, supervisor: "with approval") -> ValueError ; (not an access request) -> ValueError
    """
    # Step 1: The right to create users, allowed outright, because approving creates a user
    if record is None or not record.is_active or record.state(DECIDING_CAPABILITY) != ALLOWED:
        raise ValueError("deciding an access request needs Create & edit users")
    row = await approvals.get(db, customer_code, reference)
    if row is None or row.kind not in DECIDED_BY_USER_MANAGERS:
        raise ValueError(f"{reference!r} is not an access or role request")
    # Step 2: Settle what is decided before anything is recorded, so a bad change or a missing
    # reason leaves the request pending for the approver to correct (chunk 272)
    if approve:
        changes = await _settled_changes(db, customer_code, row, changes)
    else:
        note = (note or "").strip()
        if not note:
            raise ValueError("give a reason to decline; the person reads it and may ask again")
        changes = None
    # Step 3: The approvals queue records the decision and, on approval, creates the user
    return await approvals.decide(db, customer_code, reference, approve=approve,
                                  decided_by=record.object_id, decided_by_name=record.display_name,
                                  changes=changes, note=note, now=now)


#: What an approver may change on each kind of request before approving it (chunk 272).
CHANGEABLE = {KIND: frozenset({"role", "site_ids", "all_sites"}), ROLE_KIND: frozenset({"role"})}


async def _settled_changes(db: AsyncSession, customer_code: str, row: AccessApproval,
                           changes: dict | None) -> dict | None:
    """The approver's changes, checked and made whole, or None when nothing is changed.

    (USR-14 asks BRI, changes {site_ids: [LON]}) -> {site_ids: [LON], all_sites: False} ;
    ({all_sites: True}) -> {all_sites: True, site_ids: []} ; ({email: ...}) -> ValueError
    """
    if not changes:
        return None
    # Step 1: Only the parts the requester chose may change, so an approver never re-points a
    # request at another person or another email
    extra = set(changes) - CHANGEABLE[row.kind]
    if extra:
        allowed = "the role and the sites" if row.kind == KIND else "the role"
        raise ValueError(f"an approver may change only {allowed}, not {', '.join(sorted(extra))}")
    settled = dict(changes)
    # Step 2: Sites and "all sites" exclude each other, so the user is never granted both
    if row.kind == KIND and ("site_ids" in settled or "all_sites" in settled):
        if "all_sites" in settled:
            is_all = bool(settled["all_sites"])
        else:
            is_all = not settled["site_ids"] and bool(row.payload.get("all_sites"))
        site_ids = [] if is_all else list(settled.get("site_ids", row.payload.get("site_ids") or []))
        if not is_all and not site_ids:
            raise ValueError("choose at least one site, or all sites")
        settled["all_sites"], settled["site_ids"] = is_all, site_ids
    # Step 3: Check the result against the customer's roles and sites, as a request is checked
    granted = {**row.payload, **settled}
    await users.validate_change(db, customer_code, users.UserChange(
        role_code=granted.get("role"),
        site_ids=None if row.kind != KIND or granted.get("all_sites") else tuple(granted["site_ids"])))
    return settled


async def submit_role_request(db: AsyncSession, customer_code: str, object_id: str, role: str, *,
                              reason: str | None, now: datetime) -> AccessApproval:
    """Queue a person's request for another role (the queue audits it); their pending one when
    they have it (chunk 270).

    (Sue, supervisor, asks ops_manager) -> pending USR-n "Role: Sue Super → Ops manager" ;
    (her own role, an unknown role, no active user) -> ValueError
    """
    # Step 1: Only an active person may ask, and only for a role they do not have yet
    user = await users.get_user(db, customer_code, object_id)
    if user is None or user.status != "active":
        raise ValueError("you have no active eSmart Eye user")
    if role == user.role_code:
        raise ValueError("you already have that role")
    await users.validate_change(db, customer_code, users.UserChange(role_code=role))
    pending = (await db.execute(select(AccessApproval).where(
        AccessApproval.customer_code == customer_code, AccessApproval.kind == ROLE_KIND,
        AccessApproval.requested_by == object_id, AccessApproval.status == "pending"))).scalar_one_or_none()
    if pending is not None:
        return pending
    # Step 2: Queue it in the approvals queue, named in the customer's own role names
    names = await roles.role_names(db, customer_code)
    return await approvals.request(
        db, customer_code, kind=ROLE_KIND, requested_by=object_id,
        requested_by_name=user.display_name, requested_via="self",
        title=f"Role: {user.display_name} → {names.get(role, role)}"[:200], detail=reason or None,
        payload={"object_id": object_id, "role": role}, now=now)


async def state_for(db: AsyncSession, customer_code: str, object_id: str, *,
                    now: datetime) -> dict | None:
    """What a person sees of their newest request: its state, what it grants, any reason.

    (Jo, USR-14 pending) -> {"reference": "USR-14", "status": "pending", ...} ; (never asked) -> None
    """
    row = await _newest(db, customer_code, object_id)
    if row is None:
        return None
    return request_payload(row, await roles.role_names(db, customer_code))


async def newest_per_requester(db: AsyncSession, customer_code: str, *,
                               since: datetime) -> dict[str, AccessApproval]:
    """Each requester's newest request made since a moment, for the edge's rows.

    (Jo asked twice, Max once, all this week) -> {"u-jo": the newer one, "u-max": his}
    """
    rows = (await db.execute(
        select(AccessApproval)
        .where(AccessApproval.customer_code == customer_code, AccessApproval.kind == KIND,
               AccessApproval.created_at >= since)
        .order_by(AccessApproval.created_at))).scalars()
    return {row.requested_by: row for row in rows}


def request_payload(row: AccessApproval, role_names: dict[str, str]) -> dict:
    """One request as its requester sees it: what it grants after any changes; never the email.

    (USR-14 approved with role shift_lead) -> {"status": "approved", "role": "shift_lead", ...}
    """
    granted = {**row.payload, **(row.changes or {})}
    return {"reference": row.reference, "status": row.status, "role": granted.get("role"),
            "role_name": role_names.get(granted.get("role") or "", granted.get("role")),
            "site_ids": list(granted.get("site_ids") or []),
            "all_sites": bool(granted.get("all_sites")), "note": row.note,
            "expires_at": row.expires_at.isoformat(),
            "decided_at": row.decided_at.isoformat() if row.decided_at else None}


async def _newest(db: AsyncSession, customer_code: str, object_id: str, *,
                  status: str | None = None) -> AccessApproval | None:
    where = [AccessApproval.customer_code == customer_code, AccessApproval.kind == KIND,
             AccessApproval.requested_by == object_id]
    if status is not None:
        where.append(AccessApproval.status == status)
    return (await db.execute(select(AccessApproval).where(*where)
                             .order_by(AccessApproval.created_at.desc()).limit(1))).scalar_one_or_none()
