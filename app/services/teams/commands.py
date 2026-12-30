"""Actions a Teams job can carry instead of a question (chunk 150).

The at-risk check is answered here; every other family (access, advisories, tasks, groups, the
watchlist) lives with its own service and is routed to it.
The consumer hands the whole job here; this module opens its own short session, calls the same
store function the web API uses, and returns the one-line confirmation the tab shows. A refused
command raises, and the consumer turns that into a short error sentence.
"""

from __future__ import annotations

from datetime import date, datetime, timezone

from app.config.database import async_session
from app.services.analytics_at_risk import check_store
from app.services import access, scoped_data
from app.services.advisories import actions as advisory_actions
from app.services.advisories import level_commands
from app.services.teams import delivery_explanations
from app.services.teams import delivery_lookup
from app.services.teams import delivery_pictures
from app.services.ask import demo as demo_actions
from app.services.ask import forms as ask_forms
from app.services.tasks import commands as task_commands
from app.services.groups import commands as group_commands
from app.services.triggers import commands as trigger_commands
from app.services.watchlist import commands as watch_commands
from app.services.preferences import commands as preference_commands
from app.services.teams.contracts import ACCESS_COMMAND_KINDS, QuestionJob
from app.services.teams.command_outcome import CommandOutcome, Refused
from app.services.test_mode import commands as test_commands
from app.services.test_mode import store as test_store


def _departure_date(text: str | None) -> date | None:
    if not text:
        return None
    try:
        return date.fromisoformat(text)
    except ValueError:
        raise ValueError(f"departure_date {text!r} is not YYYY-MM-DD")


def unwrap_form(job: QuestionJob) -> QuestionJob:
    """The job with a confirmed Ask form turned into its command's own fields, for the families
    whose forms Ask offers (access, groups), so those services never know about Ask (chunk 219).

    (access_set_user {form_id: change_user, values: {...}}) -> access_set_user {object_id, role, ...} ;
    (watch_add {...}, or no form) -> the job unchanged
    """
    command = job.command
    if command is None or not (command.kind in group_commands.KINDS or command.kind.startswith("access_")):
        return job
    command = command.model_copy(update={"payload": ask_forms.unwrap(dict(command.payload))})
    return job.model_copy(update={"command": command})


#: step 90: the commands that act on data, refused while the sender is in Test.
#: chunk 306a: group, channel and trigger changes too (they slipped through before).
#: chunk 424: scheduling a published review too, because it books a routine on live data.
DATA_ACTION_PREFIXES = ("watch_", "task_", "template_", "review_", "at_risk_", "group_", "channel_",
                        "trigger_", "stock_levels_", "delivery_")
DATA_ACTIONS = ("advisory_act", "mcp_approve")
IN_TEST = "Not available on test data: go back to Live to do this"


def is_data_action(kind: str) -> bool:
    """Whether a command acts on data, and so is refused in Test.

    >>> is_data_action("watch_add"), is_data_action("advisory_act"), is_data_action("preference_set")
    (True, True, False)
    >>> is_data_action("channel_set"), is_data_action("group_join"), is_data_action("trigger_set")
    (True, True, True)
    >>> is_data_action("review_create")
    True
    """
    return kind in DATA_ACTIONS or kind.startswith(DATA_ACTION_PREFIXES)


async def refuse_in_test(job: QuestionJob) -> None:
    """Raise Refused when the sender looks at test data; return when they are on live data."""
    async with async_session() as db:
        if await test_store.current(db, job.customer_code, job.sender_object_id) is not None:
            raise Refused(IN_TEST)


async def run_command(job: QuestionJob, *, run_query=None) -> str | CommandOutcome:
    """Route one command to its service; `run_query` lets a routine's "Run now" answer its question
    (step 15; the consumer passes its agent runner)."""
    command = job.command
    if command is None:
        raise ValueError("the job carries no command")
    job = unwrap_form(job)
    command = job.command
    # step 90: switching to test data and back lives with the test mode service
    if command.kind in test_commands.KINDS:
        return await test_commands.run(job)  # a CommandOutcome: the line
    # step 90: what acts on data is refused while the sender looks at test data, so nothing is
    # watched, scheduled, acknowledged or checked from a test company
    if is_data_action(command.kind):
        await refuse_in_test(job)
    # a person's preferences (program step 2) live with the preferences service
    if command.kind in preference_commands.KINDS:
        return await preference_commands.run(job)  # a CommandOutcome: the line
    # the customer's sites and their places (program step 4) live with access tenancy
    if command.kind in access.SITE_COMMAND_KINDS:
        return await access.run_site_command(job)  # a CommandOutcome: the line
    # the data space's WMS companies (chunk 278) live with access tenancy too
    if command.kind in access.COMPANY_COMMAND_KINDS:
        return await access.run_company_command(job)  # a CommandOutcome: the line
    # the watchlist (step 14) lives with the watchlist service
    if command.kind in watch_commands.KINDS:
        return await watch_commands.run(job)  # a CommandOutcome: the line, a receipt or a choice
    # a person's check triggers (Phase 4) live with the triggers service
    if command.kind in trigger_commands.KINDS:
        return await trigger_commands.run(job)  # a CommandOutcome: the line and the receipt
    # the groups and channels (step 12) live with the groups service
    if command.kind in group_commands.KINDS:
        return await group_commands.run(job)  # a CommandOutcome: the line and the receipt
    # the Tasks tab's actions (step 10) live with the tasks service
    if command.kind in task_commands.KINDS:
        return await task_commands.run(job, run_query=run_query)  # a CommandOutcome: the line and the receipt
    # the Advisories tab's actions (step 9) live with the advisories service
    if command.kind == "advisory_act":
        return await advisory_actions.run(job)  # a CommandOutcome: the line and the receipt
    # an Approve press on an Approval card (chunk 418) runs the backend executor, never a model
    if command.kind == "mcp_approve":
        from app.config.database import async_session
        from app.services.analytics_agent.mcp_approvals import McpApprovals

        return await McpApprovals(async_session).run(job)  # a CommandOutcome: the line, receipt
    # a confirmed demo form (step 18) is recorded as a demo and changes nothing
    if command.kind == "demo_act":
        return await demo_actions.run(job)  # a CommandOutcome: the demo line and its receipt
    # the numbers that decide a stock level (chunk 336) live with the advisories service
    if command.kind in level_commands.KINDS:
        return await level_commands.run(job)  # a CommandOutcome: the line and the receipt
    # one delivery looked up by its number (chunk 428) lives with the Deliveries page's finder
    if command.kind in delivery_lookup.KINDS:
        return await delivery_lookup.run(job)  # a CommandOutcome: the line; the row is under the job
    # the pictures of a looked-up delivery (chunk 429), read from the store the WMS kept them in
    if command.kind in delivery_pictures.KINDS:
        return await delivery_pictures.run(job)  # a CommandOutcome: the line; the rows are under the job
    # marking a delivery as explained (chunk 358) lives with the Deliveries page
    if command.kind in delivery_explanations.KINDS:
        return await delivery_explanations.run(job)  # a CommandOutcome: the line and the receipt
    # the Admin tab's actions (step 7c) live with the access service
    if command.kind in ACCESS_COMMAND_KINDS:
        return await access.run_admin_command(job)  # a CommandOutcome: the line and the receipt
    return await _run_at_risk(job)


#: chunk 310: marking a delivery checked is acting on the board, the same right the edge checks
AT_RISK_CAPABILITY = "run_actions"


async def _run_at_risk(job: QuestionJob) -> str:
    """Record or take back a person's check of one delivery on the at-risk board; the tab's line.

    (supervisor, at_risk_check D1) -> "checked · delivery D1 · Sam" ; (no record, or a role
    without run_actions) -> Refused, nothing written ; (no delivery_number) -> ValueError
    """
    command = job.command
    if not command.delivery_number:
        raise ValueError("an at-risk command names a delivery_number")
    actor = (command.by or job.sender_name or check_store.DEFAULT_ACTOR).strip()[:128]
    departure_date = _departure_date(command.departure_date)
    now = datetime.now(timezone.utc)
    async with async_session() as db:
        # Step 1: The sender's own record decides, as for every other command, otherwise anyone
        # who can put a job on the queue (no record, switched off, a Picker) could mark a delivery
        # checked and hide it from the people watching the board
        record = await access.access_record_for(db, job.customer_code, job.sender_object_id)
        decision = access.decide(record, AT_RISK_CAPABILITY)
        if not decision.is_allowed:
            raise Refused(decision.reason or f"{AT_RISK_CAPABILITY} is not allowed for you")
        # Step 2: Write the check on the enabled company's row and say what changed
        # the delivery is the enabled company's (chunk 290): another company of the data space
        # can use the same delivery number, and a person's check must never land on its row
        company = await scoped_data.company_for(db, job.customer_code)
        if command.kind == "at_risk_check":
            row = await check_store.check(db, job.customer_code, command.delivery_number, actor=actor, note=command.note,
                                          now=now, departure_date=departure_date, company=company)
            await db.commit()
            return f"checked · delivery {row.delivery_number} · {actor}"
        if command.kind == "at_risk_uncheck":
            row = await check_store.uncheck(db, job.customer_code, command.delivery_number, actor=actor, now=now,
                                            departure_date=departure_date, company=company)
            await db.commit()
            return f"check removed · delivery {row.delivery_number} · {actor}"
    raise ValueError(f"unknown command {command.kind!r}")
