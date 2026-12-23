"""What a person does with their tasks (stage D, step 10), arriving as the `task_create` and
`task_update` commands on the question queue: make a reminder or a schedule (from the Tasks
tab, from an advisory, or from a confirmed Ask form), and pause, resume, run now, finish, stop,
delete or edit one of their own. The actor's record decides (an active record; a schedule needs
`ask`, because it runs questions); every change is one audit line; the person's `USER#<id>#TASKS`
row is mirrored at once. Used by app/services/teams/commands.py.

Since program step 3 a person also sets a routine up for colleagues (`task_propose`), each of
whom accepts or declines it (`task_proposal_answer`); the sender withdraws one not yet answered
(`task_proposal_withdraw`). And a person has at most as many active routines as the customer
allows, whichever way a routine would become active.

Since chunk 299 an Admin publishes a routine as a template (`template_publish`) and retires one
(`template_retire`); a template never runs. A person adopts one with `task_create` naming it,
which makes their own routine in their own scope, shown to them.

Since chunk 424 a person schedules a published review for themselves (`review_create`): the
Daily or the Weekly review, a site they can access, the time and, for a Weekly review, the
weekday. What it reads is the published review's (`reviews.py`), never the person's.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from sqlalchemy.ext.asyncio import AsyncSession

from app.config.database import async_session
from app.persistence.repositories.customer_repository import get_customer_timezone
from app.persistence.repositories.site_repository import SiteRepository
from app.services import access, preferences, scoped_data
from app.services.teams.command_outcome import CommandOutcome, Refused, receipt
from app.services.tasks import delivery, forms, proposals, reviews, runner, specs, store, templates
from app.services.tasks import mirror as tasks_mirror
from app.services.tasks import scope as routine_scope
from app.services.teams.contracts import QuestionJob
from app.services.teams.mirror import MirrorWriter, build_mirror_writer_from_settings
from app.services.teams import scope_label
from app.settings import settings

logger = logging.getLogger(__name__)

FORM_IDS = ("new_reminder", "new_schedule")
OWN_KINDS = ("task_create", "task_update")
PROPOSAL_KINDS = ("task_propose", "task_proposal_answer", "task_proposal_withdraw")
TEMPLATE_KINDS = ("template_publish", "template_retire")
REVIEW_KINDS = ("review_create",)
KINDS = OWN_KINDS + PROPOSAL_KINDS + TEMPLATE_KINDS + REVIEW_KINDS
ADMIN_ROLE = "admin"


async def run(job: QuestionJob, *, session_factory=None, mirror: MirrorWriter | None = None,
              now: datetime | None = None, run_query: runner.RunQuery | None = None) -> CommandOutcome:
    """Run one task command for the job's sender; the line the page shows, with a receipt.
    `run_query` answers a routine's question for "Run now" (step 15); without it a check cannot run.

    (task_create reminder) -> "added to your routines · Fri 13 Nov, 17:45 · Check…" + receipt with Undo ;
    (task_update pause by another person) -> Refused
    """
    command = job.command
    if command is None or command.kind not in KINDS:
        raise ValueError("the job carries no task command")
    now = now or datetime.now(timezone.utc)
    actor = access.Actor(job.sender_object_id, job.sender_name)
    factory = session_factory or async_session
    async with factory() as db:
        # Step 1: The actor's own record decides, so a forged job cannot make tasks for someone
        # else or run questions a role may not ask
        record = await access.access_record_for(db, job.customer_code, job.sender_object_id)
        if record is None or not record.is_active:
            raise Refused("you have no active access record")
        # the directory the person works from is learned here too, so a routine's bell knows
        # where to ring from its first run. It is written and committed on its own: kept in
        # this transaction it would lock the person's row for the whole command, and "Run now"
        # would wait on itself, because the routine's run stamps the same row in its own session
        async with factory() as stamp_db:
            await access.touch_last_active(stamp_db, job.customer_code, job.sender_object_id, now=now,
                                           tenant_id=job.tenant_id)
            await stamp_db.commit()
        tz = ZoneInfo(await get_customer_timezone(db, job.customer_code))
        payload = dict(command.payload)
        # the people whose rows moved: the sender, and for a proposal the colleagues too
        touched = [actor.object_id]
        if command.kind == "task_create":
            text, task, undo = await _create(db, job, record, actor, payload, now, tz)
        elif command.kind == "task_update":
            text, task, undo = await _update(db, job, record, actor, payload, now, tz, run_query=run_query)
        elif command.kind in TEMPLATE_KINDS:
            text, task, undo = await _template(db, job, record, actor, payload, now)
        elif command.kind in REVIEW_KINDS:
            text, task, undo = await _review(db, job, record, actor, payload, now, tz)
        else:
            text, task, undo, others = await _proposal(db, job, record, actor, payload, now, tz)
            touched += others
        await db.commit()
        # Step 2: Mirror the rows now; a failed mirror is a line, the loop rewrites it
        writer = mirror if mirror is not None else build_mirror_writer_from_settings()
        if writer is not None:
            # a template command changes the company's list, not anyone's routines
            if command.kind in TEMPLATE_KINDS:
                touched = []
                try:
                    await templates.mirror_company(db, writer, job.customer_code, now=now)
                except Exception:
                    logger.warning("templates of %s not mirrored after %s", job.customer_code, command.kind,
                                   exc_info=True)
            for object_id in dict.fromkeys(touched):
                try:
                    await tasks_mirror.mirror_user(db, writer, job.customer_code, object_id, now=now)
                except Exception:
                    logger.warning("tasks of %s not mirrored after %s", object_id, command.kind, exc_info=True)
        return CommandOutcome(text, (receipt(text, reference=str(task.id), now=now, undo=undo),))


async def _check_room(db: AsyncSession, record: access.AccessRecord) -> None:
    """Refuse one more active routine for a person who is at the customer's limit.

    (Sam has 20 active, the limit is 20) -> Refused naming the number ; (19 active) -> fine
    """
    limit = await preferences.max_active_routines(db, record.customer_code)
    active = await store.active_count(db, record.customer_code, record.object_id)
    if active >= limit:
        raise Refused(f"you have {active} active routine{'s' if active != 1 else ''}; the most is "
                      f"{limit}. Pause or stop one first")


def _names(names: list[str]) -> str:
    """Names as a sentence reads them.

    >>> _names(["Sam"]), _names(["Sam", "Pat"]), _names(["Sam", "Pat", "Lee"])
    ('Sam', 'Sam and Pat', 'Sam, Pat and Lee')
    """
    return names[0] if len(names) == 1 else f"{', '.join(names[:-1])} and {names[-1]}"


async def _proposal(db: AsyncSession, job: QuestionJob, record: access.AccessRecord, actor: access.Actor,
                    payload: dict, now: datetime, tz: ZoneInfo):
    """Propose a routine to colleagues, answer one, or withdraw one; the line, what the receipt
    points at, its undo, and the other people whose rows moved.

    (task_propose to Sam and Pat) -> "proposed to Sam Super and Pat Picker · …" ;
    (task_proposal_answer accept) -> "added to your routines · …" ; (not theirs) -> Refused
    """
    kind = job.command.kind
    try:
        if kind == "task_propose":
            # the Routines tab's dialog sends its form values, as it does for one's own routine
            if payload.get("form_id") in FORM_IDS:
                values = dict(payload.get("values") or {})
                parsed = (forms.reminder_from_form(values, tz=tz) if payload["form_id"] == "new_reminder"
                          else forms.schedule_from_form(values, tz=tz))
                # a colleague's routine is shown to them in the app, whatever the form said
                payload = {**payload, **parsed, "target": "me"}
            fields = proposals.clean_fields(payload, now=now, tz=tz)
            made = await proposals.propose(db, job.customer_code, sender=actor,
                                           receiver_ids=list(payload.get("to") or []), fields=fields, now=now)
            when_text = specs.when_text(fields["when"], tz)
            text = f"proposed to {_names([p.receiver_name or p.receiver_object_id for p in made])} · {when_text} · {fields['title']}"
            for row in made:
                await _audit(db, job, actor, "task.proposed", str(row.id), now,
                             f"{actor.name or actor.object_id} proposed {fields['title']} to {row.receiver_name}")
            return text, made[0], None, [p.receiver_object_id for p in made]
        proposal = await proposals.get(db, job.customer_code, str(payload.get("proposal_id") or ""))
        if proposal is None:
            raise Refused("that proposal no longer exists")
        title = proposal.fields.get("title")
        if kind == "task_proposal_withdraw":
            if proposal.sender_object_id != actor.object_id:
                raise Refused("that proposal is not yours to withdraw")
            await proposals.close(db, proposal, "withdrawn", now=now)
            text = f"withdrawn · {title} for {proposal.receiver_name}"
            await _audit(db, job, actor, "task.proposal.withdrawn", str(proposal.id), now, f"{actor.name}: {text}")
            return text, proposal, None, [proposal.receiver_object_id]
        if proposal.receiver_object_id != actor.object_id:
            raise Refused("that proposal is not for you")
        if not payload.get("accept"):
            await proposals.close(db, proposal, "declined", now=now)
            text = f"declined · {title} from {proposal.sender_name}"
            await _audit(db, job, actor, "task.proposal.declined", str(proposal.id), now, f"{actor.name}: {text}")
            return text, proposal, None, [proposal.sender_object_id]
        # Accepting makes a routine of the receiver's own, so it is checked as their own is:
        # their right to ask at the site they accept it on, and the room they have left
        site_id = _view_site(record, payload, job)
        if proposal.status == "waiting":
            if proposal.fields.get("kind") == "schedule" or proposal.fields.get("query_text"):
                decision = access.decide(record, "ask", site_id)
                if not decision.is_allowed:
                    raise Refused(decision.reason or "you cannot schedule questions")
            await _check_room(db, record)
        # the copy is saved with the receiver's own company and the sites of the view it was
        # accepted on, as their own routine made there is (chunk 312)
        company, site_ids = await routine_scope.saved_for(db, record, job.customer_code, site_id)
        task = await proposals.accept(db, proposal, site_id=site_id, tz=tz, now=now,
                                      company=company, site_ids=site_ids)
        text = f"added to your routines · {store.task_payload(task, tz)['when_text']} · {task.title}"
        await _audit(db, job, actor, "task.proposal.accepted", str(proposal.id), now,
                     f"{actor.name or actor.object_id} accepted {task.title} from {proposal.sender_name}")
        return text, task, None, [proposal.sender_object_id]
    except ValueError as exc:
        raise Refused(str(exc))


def _view_site(record: access.AccessRecord, payload: dict, job: QuestionJob) -> str | None:
    """The one site selected in the person's view when they acted, or None for All sites.

    (payload BRI) -> "BRI" ; (no site in payload, job on BRI) -> "BRI" ; ("all" or none) -> None ;
    (LON for a person of Brighton only) -> Refused
    """
    # Step 1: The page sends the context bar's site with the command; a job from elsewhere may
    # name it itself, and "All sites" is no single site, so it never narrows anything
    site_id = payload.get("site_id") or job.site_id
    if not site_id or site_id == access.ALL_SITES:
        return None
    # Step 2: Refuse a site the person may not see, otherwise a forged payload would save or run
    # a routine about a site outside their access
    if not record.may_see(site_id) and record.state("view_all_sites") != access.ALLOWED:
        raise Refused(f"site {site_id} is outside your sites")
    return str(site_id)


async def _template(db: AsyncSession, job: QuestionJob, record: access.AccessRecord, actor: access.Actor,
                    payload: dict, now: datetime):
    """Publish a template or retire one; the line, the template, and no undo.

    (template_publish by Ada, every site) -> "published as a template for Company 701 · All sites · …" ;
    (template_retire) -> "template retired · …" ; (by anyone but an Admin) -> Refused
    """
    kind = job.command.kind
    is_publish = kind == "template_publish"
    # Step 1: Only an Admin offers a routine to everyone or takes one back, because a template
    # is seen across sites its publisher's colleagues may not share
    if record.role_code != ADMIN_ROLE:
        raise Refused(f"only an Admin {'publishes' if is_publish else 'retires'} a template")
    if not is_publish:
        template = await templates.get(db, job.customer_code, str(payload.get("template_id") or ""))
        if template is None:
            raise Refused("that template no longer exists")
        if template.retired_at is None:
            template.retired_at, template.retired_by = now, actor.object_id
        text = f"template retired · {template.fields.get('title')}"
        await _template_audit(db, job, actor, "template.retired", str(template.id), text, now)
        return text, template, None
    # Step 2: A template belongs to the company in use; with none there is nothing to publish for
    company = await scoped_data.company_for(db, job.customer_code)
    if not company:
        raise Refused("no company is in use in this data space, so there is nothing to publish a template for")
    # Step 3: Made from one of the Admin's own routines, it takes what the routine asks and
    # never who owns it, where it is sent or which sites it reads
    source = payload
    if payload.get("task_id"):
        task = await store.get(db, job.customer_code, str(payload["task_id"]))
        if task is None:
            raise Refused("that routine no longer exists")
        if task.owner_object_id != actor.object_id:
            raise Refused("that routine is not yours")
        source = templates.fields_from_task(task)
    try:
        fields = templates.clean_fields(source)
        site_ids = await templates.clean_sites(db, job.customer_code, payload.get("site_ids"))
    except ValueError as exc:
        raise Refused(str(exc))
    template = await templates.publish(db, job.customer_code, actor=actor, company=company, site_ids=site_ids,
                                       fields=fields, now=now)
    label = scope_label.text(company, site_ids, names=await scope_label.site_names(db, job.customer_code))
    text = f"published as a template for {label} · {fields['title']}"
    await _template_audit(db, job, actor, "template.published", str(template.id), text, now)
    return text, template, None


async def _template_audit(db: AsyncSession, job: QuestionJob, actor: access.Actor, action: str,
                          subject_id: str, text: str, now: datetime) -> None:
    await access.record_audit_event(
        db, job.customer_code, actor_object_id=actor.object_id, actor_name=actor.name, action=action,
        decision="allowed", subject_kind="task_template", subject_id=subject_id, site_id=job.site_id,
        request_id=job.job_id, text=f"{actor.name or actor.object_id}: {text}", at=now)


async def _audit(db: AsyncSession, job: QuestionJob, actor: access.Actor, action: str, subject_id: str,
                 now: datetime, text: str) -> None:
    await access.record_audit_event(
        db, job.customer_code, actor_object_id=actor.object_id, actor_name=actor.name, action=action,
        decision="allowed", subject_kind="task_proposal", subject_id=subject_id, site_id=job.site_id,
        request_id=job.job_id, text=text, at=now)


async def sendable_groups(db: AsyncSession, customer_code: str, object_id: str) -> list[tuple[str, str]]:
    """The groups a schedule of this person may post to: every enabled group of the customer, as
    (id, name) pairs by name, each name with its sites in front ("BRI · Stock"). What is posted
    is read inside the group's sites and the owner's own, whichever is narrower (program step
    3), so any group is safe to offer."""
    from app.services.groups import store as groups_store

    return [(str(v.group.id), v.display_name) for v in await groups_store.list_groups(db, customer_code, include_disabled=False)]


async def _create(db: AsyncSession, job: QuestionJob, record: access.AccessRecord, actor: access.Actor,
                  payload: dict, now: datetime, tz: ZoneInfo):
    # Step 1: A confirmed Ask form arrives as its field values under "form"; read it into the
    # same fields the Tasks tab sends, so one path makes every task
    form_id = payload.get("form_id")
    if form_id in FORM_IDS:
        values = dict(payload.get("values") or {})
        fields = (forms.reminder_from_form(values, tz=tz) if form_id == "new_reminder"
                  else forms.schedule_from_form(values, tz=tz, groups=await sendable_groups(db, job.customer_code, actor.object_id)))
        payload = {**payload, **fields, "via": payload.get("via") or "ask"}
    kind = str(payload.get("kind") or "reminder")
    site_id = payload.get("site_id") or job.site_id
    # Step 2: A schedule runs questions, so it needs the ask capability at its site; a reminder
    # with a question attached too
    if kind == "schedule" or payload.get("query_text"):
        decision = access.decide(record, "ask", site_id)
        if not decision.is_allowed:
            raise Refused(decision.reason or "you cannot schedule questions")
    await _check_room(db, record)
    until = payload.get("until")
    # Step 3: Save the scope with the routine: the company in use and the sites of the view, so
    # every later run reads what it was made for and nothing the owner was given since
    company, site_ids = await routine_scope.saved_for(db, record, job.customer_code, site_id)
    # Step 3b: Made from a template, it must be one this person may use here; the routine is
    # theirs alone, kept inside the template's sites, and starts with no destination, because
    # a template never carries one
    if payload.get("template_id"):
        template = await templates.get(db, job.customer_code, str(payload["template_id"]))
        refusal = templates.refusal_for(template, record, company=company, view_site_id=site_id,
                                        names=await scope_label.site_names(db, job.customer_code))
        site_ids = templates.adopted_sites(template, site_ids) if refusal is None else site_ids
        if refusal is None and not site_ids:
            refusal = "this template is not for any of your sites"
        if refusal:
            raise Refused(refusal)
        payload = {**payload, "target": "me", "target_group_id": None, "via": "template",
                   "source": {"template_id": str(template.id)}}
    # Step 4: A destination is checked apart from the owner and the scope: the group must be
    # approved for this company and cover every site the routine reads, or it is not saved
    if str(payload.get("target") or "me") == "channel":
        refusal = await delivery.check_destination(db, job.customer_code, company=company, site_ids=site_ids,
                                                   group_id=payload.get("target_group_id"))
        if refusal:
            raise Refused(f"this routine cannot post there: {refusal}")
    # Step 4b (chunk 306c): Post to Teams picks one channel directly; it must be open to the owner now
    if payload.get("target_channel_id"):
        await _check_channel(db, job.customer_code, actor.object_id, payload["target_channel_id"], kind=kind,
                             company=company, site_ids=site_ids)
    # Step 4c (chunks 423, 424): A review is scheduled from the Library's own command only, so a
    # form that names a workflow is refused, otherwise it could save a review on any clock
    if (payload.get("source") or {}).get("workflow"):
        raise Refused("a review is scheduled from the Library, not from this form")
    try:
        task = await store.create(
            db, job.customer_code, owner_object_id=actor.object_id, owner_name=actor.name, kind=kind,
            title=str(payload.get("title") or ""), when=dict(payload.get("when") or {}), tz=tz, now=now,
            note=payload.get("note"), site_id=site_id, query_text=payload.get("query_text"),
            skip_if=payload.get("skip_if"), target=str(payload.get("target") or "me"),
            show_as=str(payload.get("show_as") or "table"), target_group_id=payload.get("target_group_id"),
            target_channel_id=payload.get("target_channel_id"),
            # ticked unless the person unticked it (chunk 255)
            notify_bell=bool(payload.get("notify_bell", True)),
            until=datetime.fromisoformat(str(until).replace("Z", "+00:00")) if until else None,
            created_via=str(payload.get("via") or "tab"), source=payload.get("source") or {},
            company=company, site_ids=site_ids)
    except ValueError as exc:
        raise Refused(str(exc))
    # step 15: one word for both kinds, the clock says which it is
    text = f"added to your routines · {store.task_payload(task, tz)['when_text']} · {task.title}"
    await access.record_audit_event(
        db, job.customer_code, actor_object_id=actor.object_id, actor_name=actor.name, action=f"task.created.{kind}",
        decision="allowed", subject_kind="task", subject_id=str(task.id), site_id=site_id, request_id=job.job_id,
        text=f"{actor.name or actor.object_id} set {text}", detail={"when": task.when, "via": task.created_via}, at=now)
    return text, task, {"task_id": str(task.id), "action": "delete"}


async def _review(db: AsyncSession, job: QuestionJob, record: access.AccessRecord, actor: access.Actor,
                  payload: dict, now: datetime, tz: ZoneInfo):
    """Schedule a published review for the sender; the line, the routine and its undo (chunk 424).

    (Sam, week, BRI, 16:00, Friday) -> "added to your routines · Every Friday at 16:00 · Weekly
    review" ; (a site outside Sam's) -> Refused ; (a person with no ask at the site) -> Refused
    """
    # Step 1: One site the person can access now, otherwise the review would read a site
    # outside their access or a whole company at once
    site_id = str(payload.get("site_id") or "")
    if not site_id or site_id == access.ALL_SITES:
        raise Refused("a review is about one site: pick one")
    active = {s.site_id for s in await SiteRepository(db).list_active(job.customer_code)}
    if site_id not in active or not record.may_see(site_id):
        raise Refused(f"site {site_id} is outside your sites")
    # Step 2: A review reads figures as its owner, so it needs ask at that site, as every run
    # checks again; and it counts toward the person's routines
    decision = access.decide(record, "ask", site_id)
    if not decision.is_allowed:
        raise Refused(decision.reason or "you cannot schedule a review")
    await _check_room(db, record)
    # Step 3: Save it with the scope of that one site and the published review's own reading
    company, site_ids = await routine_scope.saved_for(db, record, job.customer_code, site_id)
    try:
        task = await reviews.create(
            db, job.customer_code, owner_object_id=actor.object_id, owner_name=actor.name,
            period=str(payload.get("period") or ""), site_id=site_id, at=payload.get("time"),
            weekday=payload.get("weekday"), tz=tz, now=now, company=company, site_ids=site_ids)
    except ValueError as exc:
        raise Refused(str(exc))
    text = f"added to your routines · {store.task_payload(task, tz)['when_text']} · {task.title}"
    await access.record_audit_event(
        db, job.customer_code, actor_object_id=actor.object_id, actor_name=actor.name,
        action="task.created.review", decision="allowed", subject_kind="task",
        subject_id=str(task.id), site_id=site_id, request_id=job.job_id,
        text=f"{actor.name or actor.object_id} set {text}",
        detail={"when": task.when, "via": task.created_via, "period": task.source.get("period")},
        at=now)
    return text, task, {"task_id": str(task.id), "action": "delete"}


async def _check_channel(db: AsyncSession, customer_code: str, object_id: str, channel_id, *, kind: str,
                         company: str | None, site_ids) -> None:
    """Refuse a channel the owner may not post this routine's scope to; only a schedule posts."""
    from app.services.triggers import eligibility

    if kind != "schedule":
        raise Refused("only a scheduled report posts to Teams")
    problem = await eligibility.channel_problem(db, customer_code, object_id, channel_id, company=company,
                                                site_ids=site_ids)
    if problem:
        raise Refused(f"this routine cannot post there: {problem}")


async def _update(db: AsyncSession, job: QuestionJob, record: access.AccessRecord, actor: access.Actor,
                  payload: dict, now: datetime, tz: ZoneInfo, *, run_query: runner.RunQuery | None = None):
    task = await store.get(db, job.customer_code, str(payload.get("task_id") or ""))
    if task is None:
        raise Refused("that task no longer exists")
    if task.owner_object_id != actor.object_id:
        raise Refused("that task is not yours")
    action = str(payload.get("action") or "")
    if action not in store.ACTIONS:
        raise Refused(f"unknown task action {action!r}")
    # Step 0: The routine actions of step 15 write a ledger row or make a new task instead of
    # changing the row; each is one audit line like the rest
    if action in ("run_now", "done", "skip", "plan_again", "copy"):
        return await _routine_action(db, job, record, actor, task, action, payload, now, tz, run_query=run_query)
    # Step 1: A delete from a receipt's Undo is only good while the window is open; a delete from
    # the Tasks tab is a stop and is always allowed
    if action == "delete" and payload.get("via") == "undo":
        if now - task.created_at > timedelta(minutes=settings.teams_undo_minutes):
            raise Refused("the undo window has passed; stop it from the Tasks tab instead")
    # Step 2: An edit from the tab's dialog arrives as the form's values; read it the way a new
    # one is read, so the two paths cannot drift
    fields = dict(payload.get("fields") or {})
    if fields.get("form_id") in FORM_IDS:
        values = dict(fields.get("values") or {})
        parsed = (forms.reminder_from_form(values, tz=tz) if fields["form_id"] == "new_reminder"
                  else forms.schedule_from_form(values, tz=tz, groups=await sendable_groups(db, job.customer_code, actor.object_id)))
        fields = {k: v for k, v in parsed.items() if k in store.EDITABLE}
    # chunk 306c: a newly chosen channel must be one the owner may post the routine's scope to now
    if action == "edit" and fields.get("target_channel_id"):
        await _check_channel(db, job.customer_code, actor.object_id, fields["target_channel_id"], kind=task.kind,
                             company=task.company, site_ids=task.site_ids)
    # bringing a routine back to life needs room like a new one does
    if action in ("resume", "repeat") and task.status != "active":
        await _check_room(db, record)
    try:
        text = store.apply(task, action, fields, now=now, tz=tz)
    except ValueError as exc:
        raise Refused(str(exc))
    await access.record_audit_event(
        db, job.customer_code, actor_object_id=actor.object_id, actor_name=actor.name, action=f"task.{action}",
        decision="allowed", subject_kind="task", subject_id=str(task.id), site_id=task.site_id, request_id=job.job_id,
        text=f"{actor.name or actor.object_id}: {text}", at=now)
    return text, task, None


async def _routine_action(db: AsyncSession, job: QuestionJob, record: access.AccessRecord, actor: access.Actor,
                          task, action: str, payload: dict, now: datetime, tz: ZoneInfo, *,
                          run_query: runner.RunQuery | None):
    """The step 15 actions on one routine: run it by hand, tick it done or skipped with a note,
    plan it again at a new time, or copy it as a new one.

    (check, "run_now") -> "ran · Short products list · GINGER was short…" ; ("done", note) -> "done · …"
    """
    undo = None
    if action == "run_now":
        # Step 1: A by-hand run of a question needs the ask capability like a schedule does, and
        # the runner; the clock is untouched, the answer is the receipt's line
        if task.status not in ("active", "paused"):
            raise Refused("that routine has ended; plan it again first")
        view_site_id = _view_site(record, payload, job)
        if task.query_text:
            decision = access.decide(record, "ask", view_site_id or task.site_id)
            if not decision.is_allowed:
                raise Refused(decision.reason or "you cannot run questions")
            if run_query is None:
                raise Refused("questions cannot be run from here; try again in a moment")
        # the run stays inside the view it was started from: the site selected, or All sites
        try:
            run = await runner.run_by_hand(db, task, actor_object_id=actor.object_id, actor_name=actor.name,
                                           now=now, run_query=run_query, view_site_id=view_site_id)
        except ValueError as exc:
            raise Refused(str(exc))
        first_line = (run.text or run.error or "").strip().split("\n", 1)[0][:160]
        text = f"ran · {task.title}" + (f" · {first_line}" if first_line else "")
        if run.outcome == "failed":
            text = f"could not run · {task.title} · {first_line}"
        detail = {"run_id": str(run.id), "outcome": run.outcome}
    elif action in ("done", "skip"):
        note = str(payload.get("note") or "").strip()[:500] or None
        run = await runner.complete(db, task, actor_object_id=actor.object_id, actor_name=actor.name,
                                    outcome="done" if action == "done" else "skipped", note=note, now=now)
        word = "done" if action == "done" else "skipped"
        text = f"{word} · {task.title}" + (f" · {note}" if note else "")
        detail = {"run_id": str(run.id), "note": note, "still_active": task.status == "active"}
    elif action == "plan_again":
        # Step 2: Plan again is a new routine with the same content on a new time, so the old
        # one's history stays whole; the receipt's Undo deletes the new one
        when = payload.get("when")
        if not when:
            raise Refused("plan_again needs the new time")
        await _check_room(db, record)
        try:
            task = await store.copy_from(db, task, overrides={"when": when}, tz=tz, now=now, created_via="plan_again")
        except ValueError as exc:
            raise Refused(str(exc))
        text = f"planned again · {store.task_payload(task, tz)['when_text']} · {task.title}"
        undo = {"task_id": str(task.id), "action": "delete"}
        detail = {"from_task_id": task.source.get("task_id"), "when": task.when}
    else:
        # Step 3: Copy as new takes the dialog's values the way an edit does, or plain fields
        fields = dict(payload.get("fields") or {})
        if fields.get("form_id") in FORM_IDS:
            values = dict(fields.get("values") or {})
            fields = (forms.reminder_from_form(values, tz=tz) if fields["form_id"] == "new_reminder"
                      else forms.schedule_from_form(values, tz=tz, groups=await sendable_groups(db, job.customer_code, actor.object_id)))
        fields = {k: v for k, v in fields.items() if k in store.EDITABLE}
        await _check_room(db, record)
        try:
            task = await store.copy_from(db, task, overrides=fields, tz=tz, now=now, created_via="copy")
        except ValueError as exc:
            raise Refused(str(exc))
        text = f"copied · {store.task_payload(task, tz)['when_text']} · {task.title}"
        undo = {"task_id": str(task.id), "action": "delete"}
        detail = {"from_task_id": task.source.get("task_id"), "fields": sorted(fields)}
    await access.record_audit_event(
        db, job.customer_code, actor_object_id=actor.object_id, actor_name=actor.name, action=f"task.{action}",
        decision="allowed", subject_kind="task", subject_id=str(task.id), site_id=task.site_id, request_id=job.job_id,
        text=f"{actor.name or actor.object_id}: {text}", detail=detail, at=now)
    return text, task, undo
