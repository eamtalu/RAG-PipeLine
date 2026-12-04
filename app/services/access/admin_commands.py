"""The Admin tab's writes (stage D, step 7c), arriving as commands on the question queue: create
or change a user, deactivate one, set a matrix cell, decide a request, or ask for more access
for oneself. The actor's own record decides first (the job's claims are never trusted); an
action the matrix marks "with approval" becomes a request instead of acting; everything is
audited by the service it calls, and the customer's access rows are mirrored at once.
Used by app/services/teams/commands.py, which unwraps a confirmed Ask form before dispatch.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone

from sqlalchemy.ext.asyncio import AsyncSession

from app.config.database import async_session
from app.services.access import audit
from app.services.access import edge_mirror as access_mirror
from app.services.access.authorization import matrix as matrix_file
from app.services.access.authorization import records
from app.services.access.authorization import roles
from app.services.access.authorization.matrix import WRITABLE_STATES
from app.services.access.people import access_requests, approvals, deletion, users, welcome
from app.services.teams.command_outcome import CommandOutcome, Refused, receipt
from app.services.teams.contracts import ACCESS_COMMAND_KINDS, QuestionJob
from app.services.teams.mirror import MirrorWriter, build_mirror_writer_from_settings
from app.services.teams.mirror_rows import normalize_email
from app.settings import settings

logger = logging.getLogger(__name__)




async def run(job: QuestionJob, *, session_factory=None, mirror: MirrorWriter | None = None,
              now: datetime | None = None) -> CommandOutcome:
    """Run one access command for the job's sender; the one line the page shows, with a receipt
    block where the action can be undone.

    (admin: access_set_user u-9 supervisor BRI) -> "created Jo Bloggs as Supervisor for BRI" + receipt ;
    (supervisor: the same) -> "sent for approval · USR-3" + receipt ; (picker: the same) -> Refused ;
    (no record: access_claim jo@cust.com) -> "access ready for Jo Bloggs" (step 43)
    """
    command = job.command
    if command is None or command.kind not in ACCESS_COMMAND_KINDS:
        raise ValueError("the job carries no access command")
    now = now or datetime.now(timezone.utc)
    actor = users.Actor(job.sender_object_id, job.sender_name)
    factory = session_factory or async_session
    async with factory() as db:
        # a confirmed Ask form (step 18) was unwrapped into its own fields by the router
        payload = dict(command.payload)
        if command.kind == "access_claim":
            # Step 1a: A claim comes from a person with no record yet, so it cannot be decided by
            # one; claim_invite checks the invite, the domain and the object id instead
            outcome = await _claim(db, job, actor, payload, now)
        elif command.kind in _SELF_REQUEST_HANDLERS:
            # Step 1b: A person's own access request (chunk 265) comes from someone with no record
            # either; the service checks their domain and that they have no user yet
            outcome = await _SELF_REQUEST_HANDLERS[command.kind](db, job, payload, now)
        else:
            # Step 1: The actor's own record decides, so a forged job cannot act beyond its sender
            record = await records.access_record_for(db, job.customer_code, job.sender_object_id)
            if record is None or not record.is_active:
                raise Refused("you have no active access record")
            handler = _HANDLERS[command.kind]
            # Step 1c: Count who may manage people before and after, and undo a change that leaves
            # nobody (chunk 271), because then only a developer could repair the customer
            managers_before = await users.count_user_managers(db, job.customer_code)
            outcome = await handler(db, job, record, actor, payload, now)
            await db.flush()
            if managers_before > 0 and await users.count_user_managers(db, job.customer_code) == 0:
                await db.rollback()
                raise Refused(LAST_MANAGER_REFUSAL)
        if isinstance(outcome, str):
            outcome = CommandOutcome(outcome)
        await db.commit()
        # Step 2: Mirror now, so the Admin tab sees the change on its next poll rather than on
        # the next sweep; a failed mirror is a line, the sweep retries within a minute
        writer = mirror if mirror is not None else build_mirror_writer_from_settings()
        if writer is not None and isinstance(outcome, DeletionOutcome):
            # Step 2a: A deleted person's own rows leave the edge (chunk 274); a failure is retried
            # by the sweep for a day, from the audit line of the deletion
            try:
                await deletion.remove_edge_rows(writer, job.customer_code, outcome.person)
            except Exception:
                logger.warning("edge rows of a deleted person in %s not removed", job.customer_code,
                               exc_info=True)
        if writer is not None:
            try:
                await access_mirror.mirror_customer(db, writer, job.customer_code, now=now)
                await db.commit()
            except Exception:
                logger.warning("access rows for %s not mirrored after %s", job.customer_code,
                               command.kind, exc_info=True)
    return outcome


async def _set_user(db: AsyncSession, job: QuestionJob, record: records.AccessRecord,
                    actor: users.Actor, payload: dict, now: datetime) -> str:
    object_id = str(payload.get("object_id") or "").strip()
    email = normalize_email(payload.get("email"))
    if not object_id and email:
        return await _invite(db, job, record, actor, payload, email, now)
    if not object_id:
        raise ValueError("an object_id or an email is required")
    # the confirmed form (step 8) names one site and a shift; the Admin tab names site_ids
    site_ids = payload.get("site_ids")
    if site_ids is None and payload.get("site_id"):
        site_ids = [payload["site_id"]]
    note = " · ".join(p for p in (str(payload.get("shift") or "").strip(), str(payload.get("note") or "").strip()) if p) or None
    change = users.UserChange(
        display_name=payload.get("display_name"), email=payload.get("email") or None,
        role_code=payload.get("role"), all_sites=payload.get("all_sites"),
        site_ids=tuple(site_ids) if site_ids is not None else None,
        capabilities=payload.get("capabilities"), status=payload.get("status"),
        starts_on=_date(payload.get("starts_on")), note=note)
    existing = await users.get_user(db, job.customer_code, object_id)
    decision = records.decide(record, "manage_users")
    # Step 1: "With approval" queues the whole change for an Ops manager; nothing is applied
    if decision.outcome == "needs_approval":
        kind = "create_user" if existing is None else "change_role"
        title = (f"New user: {change.display_name or object_id}" if existing is None
                 else f"Change {existing.display_name}")
        row = await approvals.request(
            db, job.customer_code, kind=kind, requested_by=actor.object_id,
            requested_by_name=actor.name, requested_via=payload.get("via") or "admin", title=title,
            detail=_detail(change), payload={**payload, "object_id": object_id, "site_ids": list(site_ids or [])},
            now=now)
        return CommandOutcome(
            f"sent for approval · {row.reference}",
            (receipt("Request sent to the Ops managers", status="needs_approval", reference=row.reference,
                     undo={"reference": row.reference}, now=now),))
    if not decision.is_allowed:
        raise Refused(decision.reason)
    if existing is None:
        user = await users.create_user(db, job.customer_code, object_id, change=change,
                                       actor=actor, now=now)
        text = f"created {user.display_name} as {_role_name(user.role_code)}{_sites_of(change, site_ids)}"
        return CommandOutcome(text, (receipt(text[0].upper() + text[1:], undo={"object_id": object_id}, now=now),))
    user = await users.update_user(db, job.customer_code, object_id, change=change, actor=actor,
                                   now=now)
    return f"updated {user.display_name}"


async def _deactivate_user(db: AsyncSession, job: QuestionJob, record: records.AccessRecord,
                           actor: users.Actor, payload: dict, now: datetime) -> str:
    object_id = str(payload.get("object_id") or "").strip()
    if not object_id and payload.get("email"):
        # step 43: a pending invite has no object id yet; it is found and withdrawn by email
        decision = records.decide(record, "manage_users")
        if not decision.is_allowed:
            raise Refused(decision.reason)
        user = await users.get_user_by_email(db, job.customer_code, str(payload["email"]))
        if user is None or user.object_id is not None:
            raise ValueError(f"no pending invite for {normalize_email(payload['email'])}")
        await users.update_user_row(db, user, change=users.UserChange(status="deactivated"),
                                    actor=actor, now=now)
        return f"deactivated {user.display_name}"
    if not object_id:
        raise ValueError("object_id is required")
    if object_id == actor.object_id:
        raise Refused("you cannot deactivate yourself")
    decision = records.decide(record, "manage_users")
    if not decision.is_allowed:
        raise Refused(decision.reason)
    user = await users.update_user(db, job.customer_code, object_id,
                                   change=users.UserChange(status="deactivated"), actor=actor, now=now)
    return f"deactivated {user.display_name}"


@dataclass(frozen=True)
class DeletionOutcome(CommandOutcome):
    """The line of a deletion, with who went, so `run` can remove their edge rows after the commit."""

    person: deletion.DeletedPerson | None = None


async def _delete_user(db: AsyncSession, job: QuestionJob, record: records.AccessRecord,
                       actor: users.Actor, payload: dict, now: datetime) -> DeletionOutcome:
    """Delete a deactivated person, or a withdrawn or expired invite, with what is theirs (chunk 274).

    (admin, {object_id: u-steve} deactivated) -> "deleted Steve Example" ; (active) -> Refused ;
    (with approval only) -> Refused, since a deletion cannot wait in a queue ; (oneself) -> Refused
    """
    # Step 1: Only "Create & edit users" allowed outright, because a deletion cannot be undone
    # and must not wait in a queue for someone to approve it later
    if record.state("manage_users") != "allowed":
        raise Refused("Deleting a person needs Create & edit users allowed for your role.")
    # Step 2: Find the person by object id, or an invite by its email
    object_id = str(payload.get("object_id") or "").strip()
    if object_id:
        user = await users.get_user(db, job.customer_code, object_id)
    elif payload.get("email"):
        user = await users.get_user_by_email(db, job.customer_code, str(payload["email"]))
    else:
        raise ValueError("an object_id or an email is required")
    if user is None:
        raise ValueError("no such person")
    # Step 3: Only someone already locked out, and never oneself
    why = deletion.refusal_for(user, actor.object_id, now)
    if why:
        raise Refused(why)
    person = await deletion.delete_person(db, user, actor=actor, now=now)
    return DeletionOutcome(f"deleted {person.name}", person=person)


async def _resend_welcome(db: AsyncSession, job: QuestionJob, record: records.AccessRecord,
                          actor: users.Actor, payload: dict, now: datetime) -> str:
    """Send a person's refused or failed welcome bell again (chunk 262), from People.

    (admin, {email: jo@cust.com} refused) -> "welcome sent again to Jo Bloggs" ; (sent or
    queued) -> Refused, so nobody gets two ; (no manage_users) -> Refused
    """
    # Step 1: The same right as inviting, because sending again acts on the same person
    decision = records.decide(record, "manage_users")
    if not decision.is_allowed:
        raise Refused(decision.reason)
    object_id = str(payload.get("object_id") or "").strip()
    user = (await users.get_user(db, job.customer_code, object_id) if object_id
            else await users.get_user_by_email(db, job.customer_code, str(payload.get("email") or "")))
    if user is None:
        raise Refused("no such person")
    # Step 2: Queue it again; the service refuses a sent or queued one with its reason
    try:
        await welcome.resend(db, user, actor=actor, now=now)
    except ValueError as exc:
        raise Refused(str(exc)) from None
    return f"welcome sent again to {user.display_name}"


def _requester(job: QuestionJob, payload: dict) -> access_requests.Requester:
    # the object id is the job's sender and the email the edge read from the verified token
    return access_requests.Requester(object_id=job.sender_object_id,
                                     email=str(payload.get("email") or "") or None,
                                     name=job.sender_name)


async def _self_request(db: AsyncSession, job: QuestionJob, payload: dict, now: datetime) -> str:
    """A person with no record asks for access themselves (chunk 265).

    (jo@cust.com, supervisor, [BRI]) -> "request sent · USR-14" ; (already a user, outside
    the domains, unknown role) -> Refused with the reason
    """
    choice = access_requests.Choice(
        role=str(payload.get("role") or ""), site_ids=tuple(payload.get("site_ids") or ()),
        all_sites=bool(payload.get("all_sites")), reason=payload.get("reason") or None)
    try:
        row = await access_requests.submit(db, job.customer_code, _requester(job, payload), choice,
                                           now=now)
    except ValueError as exc:
        raise Refused(str(exc)) from None
    return f"request sent · {row.reference}"


async def _withdraw_self_request(db: AsyncSession, job: QuestionJob, payload: dict,
                                 now: datetime) -> str:
    """A person takes their own pending access request back (chunk 265)."""
    try:
        row = await access_requests.withdraw(db, job.customer_code, _requester(job, payload), now=now)
    except ValueError as exc:
        raise Refused(str(exc)) from None
    return f"request withdrawn · {row.reference}"


async def _install_link_sent(db: AsyncSession, job: QuestionJob, record: records.AccessRecord,
                             actor: users.Actor, payload: dict, now: datetime) -> str:
    """Record that an Admin sent a person the install link (chunk 268), from People.

    (admin, {object_id: u-sam}) -> "install link sent to Sam Super" ; ({email: jo@...}, an invite)
    -> the same for Jo ; (no manage_users, unknown person) -> Refused
    """
    # Step 1: The same right as inviting, because it asks a colleague to add the app
    decision = records.decide(record, "manage_users")
    if not decision.is_allowed:
        raise Refused(decision.reason)
    object_id = str(payload.get("object_id") or "").strip()
    user = (await users.get_user(db, job.customer_code, object_id) if object_id
            else await users.get_user_by_email(db, job.customer_code, str(payload.get("email") or "")))
    if user is None:
        raise Refused("no such person")
    # Step 2: Remember it; a signed-in person's next open then shows the pin screen again
    await welcome.record_install_link_sent(db, user, actor=actor, now=now)
    return f"install link sent to {user.display_name}"


async def _invite(db: AsyncSession, job: QuestionJob, record: records.AccessRecord,
                  actor: users.Actor, payload: dict, email: str, now: datetime) -> CommandOutcome:
    """Invite a person by email from the Admin tab (step 43), or queue it where it needs approval.

    (admin, jo@cust.com supervisor BRI) -> "invited Jo Bloggs (jo@cust.com) as Supervisor for BRI" ;
    (supervisor) -> "sent for approval · USR-n" ; (picker) -> Refused
    """
    site_ids = payload.get("site_ids")
    if site_ids is None and payload.get("site_id"):
        site_ids = [payload["site_id"]]
    change = users.UserChange(
        display_name=payload.get("display_name"), role_code=payload.get("role"),
        all_sites=payload.get("all_sites"), site_ids=tuple(site_ids) if site_ids is not None else None,
        capabilities=payload.get("capabilities"), starts_on=_date(payload.get("starts_on")),
        note=payload.get("note") or None)
    decision = records.decide(record, "manage_users")
    existing = await users.get_user_by_email(db, job.customer_code, email)
    if existing is not None and existing.object_id is None and decision.is_allowed:
        # Step 0: An email that is still a pending invite is that invite edited, not a new one
        user = await users.update_user_row(db, existing, change=change, actor=actor, now=now)
        return CommandOutcome(f"updated {user.display_name}")
    if existing is not None and existing.object_id is None:
        raise Refused(f"{email} is already invited; ask an Ops manager to change the invite")
    # Step 1: "With approval" queues the invite for an Ops manager, as for a user added by id
    if decision.outcome == "needs_approval":
        row = await approvals.request(
            db, job.customer_code, kind="create_user", requested_by=actor.object_id,
            requested_by_name=actor.name, requested_via=payload.get("via") or "admin",
            title=f"New user: {change.display_name or email}", detail=_detail(change),
            payload={**payload, "object_id": None, "email": email, "site_ids": list(site_ids or [])},
            now=now)
        return CommandOutcome(
            f"sent for approval · {row.reference}",
            (receipt("Request sent to the Ops managers", status="needs_approval", reference=row.reference,
                     undo={"reference": row.reference}, now=now),))
    if not decision.is_allowed:
        raise Refused(decision.reason)
    user = await users.invite_user(db, job.customer_code, email, change=change, actor=actor, now=now)
    text = (f"invited {user.display_name} ({email}) as {_role_name(user.role_code)}"
            f"{_sites_of(change, site_ids)}")
    return CommandOutcome(text, (receipt(text[0].upper() + text[1:], undo={"email": email}, now=now),))


async def _claim(db: AsyncSession, job: QuestionJob, actor: users.Actor, payload: dict,
                 now: datetime) -> str:
    """Link the sender's first sign-in to their invite (step 43); the edge sends it, never the page.

    (u-jo, {email: jo@cust.com} pending) -> "access ready for Jo Bloggs" ; (no invite) -> Refused
    """
    try:
        user = await users.claim_invite(db, job.customer_code, str(payload.get("email") or ""),
                                        job.sender_object_id, name=job.sender_name, now=now)
    except ValueError as exc:
        raise Refused(str(exc)) from None
    return f"access ready for {user.display_name}"


async def _set_matrix_cell(db: AsyncSession, job: QuestionJob, record: records.AccessRecord,
                           actor: users.Actor, payload: dict, now: datetime) -> str:
    # the matrix is the Admin's alone: it changes what every other role may do
    if record.role_code != "admin":
        raise Refused("only an Admin may change the matrix")
    role, capability, state = (str(payload.get(k) or "") for k in ("role", "capability", "state"))
    # chunk 277: two states only, so a page that still offers "with approval" is told plainly
    if state not in WRITABLE_STATES:
        raise Refused("a cell is Allowed or No")
    await records.set_matrix_cell(db, job.customer_code, role, capability, state, actor=actor)
    return f"{capability} for {_role_name(role)}: {state.replace('_', ' ')}"


async def _set_role(db: AsyncSession, job: QuestionJob, record: records.AccessRecord,
                    actor: users.Actor, payload: dict, now: datetime) -> str:
    """Add a role from an existing one's permissions, or rename one (program step 4).

    ({name: "Night shift lead", copy_from: "shift_lead"}) -> "Role Night shift lead added …"
    ; ({code: "supervisor", name: "Team leader"}) -> "Role renamed …"
    """
    # roles are the Admin's alone, like the matrix: they decide what every person may do
    if record.role_code != roles.ADMIN:
        raise Refused("only an Admin may change the roles")
    code = str(payload["code"]) if payload.get("code") else None
    copy_from = str(payload["copy_from"]) if payload.get("copy_from") else None
    before = (await roles.role_names(db, job.customer_code)).get(code or "", "")
    try:
        role, is_new = await roles.set_role(
            db, job.customer_code, name=str(payload.get("name") or ""), code=code,
            copy_from=copy_from, actor=actor.object_id)
    except ValueError as exc:
        raise Refused(str(exc)) from None
    names = await roles.role_names(db, job.customer_code)
    text = (f"Role {role.name} added, starting from {names.get(copy_from or '', copy_from)}"
            if is_new else f"Role {before} renamed to {role.name}")
    await audit.record_event(
        db, job.customer_code, actor_object_id=actor.object_id, actor_name=actor.name,
        actor_kind=actor.kind, action="access.role_added" if is_new else "access.role_renamed",
        decision="allowed", subject_kind="role", subject_id=role.code, request_id=job.job_id,
        text=f"{actor.name or actor.object_id}: {text}", detail=dict(payload), at=now)
    return text


async def _retire_role(db: AsyncSession, job: QuestionJob, record: records.AccessRecord,
                       actor: users.Actor, payload: dict, now: datetime) -> str:
    """Retire a role nobody carries, or bring one back (program step 4).

    ({code: "executive", active: false}) -> "Role Executive retired" ; (people still carry it)
    -> Refused with how many ; (admin) -> Refused, always
    """
    if record.role_code != roles.ADMIN:
        raise Refused("only an Admin may change the roles")
    is_active = bool(payload.get("active"))
    try:
        role = await roles.set_active(db, job.customer_code, str(payload.get("code") or ""),
                                      is_active, actor=actor.object_id)
    except ValueError as exc:
        raise Refused(str(exc)) from None
    text = f"Role {role.name} {'brought back' if is_active else 'retired'}"
    await audit.record_event(
        db, job.customer_code, actor_object_id=actor.object_id, actor_name=actor.name,
        actor_kind=actor.kind,
        action="access.role_restored" if is_active else "access.role_retired",
        decision="allowed", subject_kind="role", subject_id=role.code, request_id=job.job_id,
        text=f"{actor.name or actor.object_id}: {text}", detail=dict(payload), at=now)
    return text


async def _decide(db: AsyncSession, job: QuestionJob, record: records.AccessRecord,
                  actor: users.Actor, payload: dict, now: datetime) -> str:
    # chunk 265/270: a person's own access or role request is decided by the right to create users
    found = await approvals.get(db, job.customer_code, str(payload.get("reference") or ""))
    if found is not None and found.kind in access_requests.DECIDED_BY_USER_MANAGERS:
        try:
            row = await access_requests.decide(
                db, job.customer_code, found.reference, record=record,
                approve=bool(payload.get("approve")), changes=payload.get("changes") or None,
                note=payload.get("note"), now=now)
        except ValueError as exc:
            raise Refused(str(exc)) from None
        return f"{row.status} {row.reference} · {row.title}"
    decision = records.decide(record, "approve")
    if not decision.is_allowed:
        raise Refused(decision.reason)
    reference = str(payload.get("reference") or "")
    approve = bool(payload.get("approve"))
    try:
        row = await approvals.decide(db, job.customer_code, reference, approve=approve,
                                     decided_by=actor.object_id, decided_by_name=actor.name,
                                     changes=payload.get("changes") or None, note=payload.get("note"),
                                     now=now)
    except ValueError as exc:
        raise Refused(str(exc)) from None
    return f"{row.status} {row.reference} · {row.title}"


async def _request(db: AsyncSession, job: QuestionJob, record: records.AccessRecord,
                   actor: users.Actor, payload: dict, now: datetime) -> str:
    # Step 1: A person asks for one capability or for more sites, for themselves only
    capability = payload.get("capability")
    site_ids = payload.get("site_ids")
    if capability:
        if capability not in matrix_file.load().capability_codes:
            raise ValueError(f"unknown capability {capability!r}")
        if record.state(capability) == "allowed":
            return f"you already have {_capability_name(capability)}"
        row = await approvals.request(
            db, job.customer_code, kind="grant_capability", requested_by=actor.object_id,
            requested_by_name=actor.name, requested_via="admin",
            title=f"{_capability_name(capability)}: {record.display_name or actor.object_id}",
            detail=payload.get("reason"), payload={"capability": capability}, now=now)
    elif site_ids:
        row = await approvals.request(
            db, job.customer_code, kind="add_sites", requested_by=actor.object_id,
            requested_by_name=actor.name, requested_via="admin",
            title=f"More sites ({', '.join(site_ids)}): {record.display_name or actor.object_id}",
            detail=payload.get("reason"), payload={"site_ids": list(site_ids)}, now=now)
    elif payload.get("role"):
        # chunk 270: another role, decided by people who may create users
        try:
            row = await access_requests.submit_role_request(
                db, job.customer_code, actor.object_id, str(payload["role"]),
                reason=payload.get("reason"), now=now)
        except ValueError as exc:
            raise Refused(str(exc)) from None
    else:
        raise ValueError("a request names a capability, site_ids or a role")
    # a role request waits for someone who may create users; the others for an approver
    who = "an admin" if row.kind == access_requests.ROLE_KIND else "an Ops manager"
    return f"requested · {row.reference} · waiting for {who}"


async def _undo(db: AsyncSession, job: QuestionJob, record: records.AccessRecord,
                actor: users.Actor, payload: dict, now: datetime) -> str:
    """A receipt's Undo: a request of one's own is withdrawn, a user one created is deactivated,
    within the undo window of the action."""
    window = timedelta(minutes=settings.teams_undo_minutes)
    if payload.get("reference"):
        row = await approvals.withdraw(db, job.customer_code, str(payload["reference"]), by=actor.object_id,
                                       by_name=actor.name, now=now)
        if now - row.created_at > window:
            raise Refused("the undo window has passed; ask an Ops manager to decline it")
        return f"withdrawn · {row.reference}"
    if payload.get("object_id"):
        user = await users.get_user(db, job.customer_code, str(payload["object_id"]))
        if user is None or user.created_by != actor.object_id:
            raise Refused("that user was not created by you")
        if now - user.created_at > window:
            raise Refused("the undo window has passed; deactivate the user from the Admin tab instead")
        await users.update_user(db, job.customer_code, user.object_id,
                                change=users.UserChange(status="deactivated"), actor=actor, now=now)
        return f"undone · {user.display_name} deactivated"
    if payload.get("email"):
        user = await users.get_user_by_email(db, job.customer_code, str(payload["email"]))
        if user is None or user.object_id is not None or user.created_by != actor.object_id:
            raise Refused("that invite was not sent by you, or has been claimed already")
        if now - user.created_at > window:
            raise Refused("the undo window has passed; withdraw the invite from the Admin tab instead")
        await users.update_user_row(db, user, change=users.UserChange(status="deactivated"),
                                    actor=actor, now=now)
        return f"undone · invite for {user.display_name} withdrawn"
    raise ValueError("an undo names a reference, an object_id or an email")


#: chunk 271: the line a change gets when it would leave nobody able to manage people
LAST_MANAGER_REFUSAL = ("This would leave nobody who can create and edit users. "
                        "Give that right to another person first.")

#: chunk 265: commands from a person with no record, decided by the service, not by a record
_SELF_REQUEST_HANDLERS = {
    "access_self_request": _self_request,
    "access_request_withdraw": _withdraw_self_request,
}

_HANDLERS = {
    "access_set_user": _set_user,
    "access_deactivate_user": _deactivate_user,
    "access_delete_user": _delete_user,
    "access_set_matrix_cell": _set_matrix_cell,
    "role_set": _set_role,
    "role_retire": _retire_role,
    "access_decide": _decide,
    "access_request": _request,
    "access_undo": _undo,
    "access_resend_welcome": _resend_welcome,
    "access_install_link_sent": _install_link_sent,
}


def _role_name(code: str) -> str:
    return next((r.name for r in matrix_file.load().roles if r.code == code), code)


def _capability_name(code: str) -> str:
    return next((c.name for c in matrix_file.load().capabilities if c.code == code), code)


def _sites_of(change: users.UserChange, site_ids) -> str:
    if change.all_sites:
        return " for all sites"
    return f" for {', '.join(site_ids)}" if site_ids else ""


def _detail(change: users.UserChange) -> str | None:
    parts = [p for p in (_role_name(change.role_code) if change.role_code else None,
                         ", ".join(change.site_ids) if change.site_ids else ("all sites" if change.all_sites else None),
                         change.note) if p]
    return " · ".join(parts) or None


def _date(value) -> date | None:
    return date.fromisoformat(value) if value else None
