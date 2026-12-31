"""Teams question consumer entrypoint: `python -m app.teams_consumer`.

Its own process, next to the web tier and the singleton background worker. Unlike the worker it may
run as several copies (one per machine, or several per machine): SQS delivers each message to one
consumer, and the edge's job store makes answer delivery idempotent, so copies never need to
coordinate. Scale by starting another instance.

This file is only the startup: `_amain` builds the queue worker and starts it beside the background
loops below. How a message is delivered exactly once is in `app/services/teams/consumer.py` (the
queue worker) and `app/services/teams/run_ledger.py`; how a question is answered is in
`app/teams_question_steps.py` (`TeamsQuestionHandler` and the steps it calls).
"""

import asyncio
import logging
import signal
import time
from functools import partial

import boto3

from app.background import setup_logging
from app.config.database import async_session, engine
from app.services import access, preferences
from app.services.advisories import runner as advisories_runner
from app.services.agent_workflows.store import PostgresWorkflowRows
from app.services.analytics_agent.mcp_approvals import sweep_due_writes
from app.services.analytics_agent.weekly_review_routine import WeeklyReviewRoutine
from app.services.ask import mirror as ask_mirror
from app.services.checks import site_checks
from app.services.groups import mirror as groups_mirror
from app.services.notifications import dispatcher as notifications
from app.services.tasks import mirror as tasks_mirror
from app.services.tasks import runner as tasks_runner
from app.services.teams import (all_sites, bell, deliveries_page, exec_home, floor_nights, floor_pacing, floor_page, forecast_detail, history,
                                releases_detail, routine_reports, scanners_page, stock_extra, stock_page)
from app import teams_question_steps as steps
from app.teams_question_steps import TeamsQuestionHandler
from app.services.teams.consumer import HttpAnswerPoster, TeamsQuestionConsumer
from app.services.teams.home_snapshot import build_writer_from_settings
from app.services.teams.run_ledger import TeamsRunLedger
from app.services.teams.home_snapshot import sweep_once as snapshot_sweep_once
from app.services.teams.mirror import ChangeTracker, build_mirror_writer_from_settings
from app.services.test_mode import mirror as test_mirror
from app.services.test_mode import pages as test_pages
from app.services.triggers import mirror as triggers_mirror
from app.services.watchlist import mirror as watch_mirror
from app.services.watchlist import runner as watch_runner
from app.settings import settings

logger = logging.getLogger(__name__)
#: workflow state, purged by the retention sweep below (chunk 408)
WORKFLOW_ROWS = PostgresWorkflowRows(async_session)


async def _purge_old_history_loop(stop: asyncio.Event) -> None:
    """Delete Ask conversation turns older than the retention, a batch at a time, every hour.

    Example, with a retention of 30 days and today 13 Dec:
        turn asked 12 Nov "how many picks today?"   -> deleted (31 days old)
        turn asked 20 Nov "which routes are late?"  -> kept
    A batch that deletes nothing ends the hour's work (step 6).
    """
    while not stop.is_set():
        try:
            while not stop.is_set():
                async with async_session() as db:
                    gone = await history.purge_once(
                        db, now=history.utc_now(),
                        retention_days=settings.teams_history_retention_days)
                if not gone:
                    break
        except Exception:
            logger.exception("teams history purge failed")
        try:
            await asyncio.wait_for(stop.wait(), timeout=settings.teams_history_purge_seconds)
        except asyncio.TimeoutError:
            pass


async def _sync_teams_bindings_loop(stop: asyncio.Event) -> None:
    """Copy new or changed Teams tenant bindings from Postgres to the edge, every minute.

    A binding says which customer a Teams organisation belongs to; the edge reads its own copy to
    decide whether a person may open the app at all, so a missing copy locks a new customer out.

    Example, an Admin onboards the company Acme:
        Postgres row    tenant_id="teams-123"  customer_code="acme"  enabled=True  mirrored_at=None
        edge item       pk="TENANT#teams-123"  sk="BINDING"  customer_code="acme"  enabled=True
        afterwards      mirrored_at=<now>, so the next minute skips the row
    A row edited later (updated_at newer than mirrored_at) is copied again; a failed copy is
    logged and tried again a minute later.
    """
    mirror = access.build_binding_mirror()
    while not stop.is_set():
        try:
            await access.sweep_bindings(mirror)
        except Exception:
            logger.exception("binding mirror sweep failed")
        try:
            await asyncio.wait_for(stop.wait(), timeout=settings.teams_binding_mirror_sweep_seconds)
        except asyncio.TimeoutError:
            pass


async def _publish_overview_loop(stop: asyncio.Event) -> None:
    """Rewrite the Overview page's numbers for every site of every bound customer, every minute.

    Example, customer "acme" with the site BRI:
        edge item   pk="EYE#acme"  sk="SITE#BRI#HOME"  payload=<today's figures>  ttl=1 hour
    Unchanged figures are skipped until the row is 20 minutes old, so it never reaches its TTL.
    The same pass builds the pages of a test company, only while someone is looking at it
    (chunk 127, step 90). Off when TEAMS_EDGE_DYNAMODB_TABLE is not set.
    """
    writer = build_writer_from_settings()
    if writer is None:
        logger.info("home snapshot loop off: TEAMS_EDGE_DYNAMODB_TABLE is not set")
        return
    # The new page's rows (stage D) go to the same table under EYE#; unchanged rows are skipped but
    # rewritten well before their one-hour TTL
    mirror = build_mirror_writer_from_settings()
    tracker = ChangeTracker(max_age_seconds=settings.teams_home_snapshot_seconds * 20)
    while not stop.is_set():
        try:
            written = await snapshot_sweep_once(writer, mirror=mirror, tracker=tracker,
                                                max_sites=settings.teams_max_sites_per_customer)
            logger.debug("home snapshot written for %s", written)
        except Exception:
            logger.exception("home snapshot sweep failed")
        # step 90: the test companies someone looks at, every minute and only while they do
        if mirror is None:
            continue
        try:
            built = await test_pages.sweep_once(mirror, tracker=tracker, max_sites=settings.teams_max_sites_per_customer,
                                                target=settings.teams_fill_rate_target,
                                                share_limit=settings.teams_provisional_share)
            if built:
                logger.debug("test_mode.pages_written %s", built)
        except Exception:
            logger.exception("test_mode.pages_sweep_failed")
        try:
            await asyncio.wait_for(stop.wait(), timeout=settings.teams_home_snapshot_seconds)
        except asyncio.TimeoutError:
            pass


def _require(value: str, name: str) -> str:
    """The setting's value, or a stop at startup naming the setting that is missing.

    ("https://queue", "TEAMS_SQS_QUEUE_URL") -> "https://queue" ;
    ("", "TEAMS_SQS_QUEUE_URL") -> SystemExit "TEAMS_SQS_QUEUE_URL must be set to run ..."
    """
    if not value:
        raise SystemExit(f"{name} must be set to run the Teams consumer")
    return value


async def _sync_access_rows_loop(stop: asyncio.Event) -> None:
    """Keep the edge's copy of who may do what in step with Postgres, every minute.

    Example, customer "acme" where an Admin made the person u-1 a Supervisor of BRI:
        edge items  pk="EYE#acme"  sk="USER#u-1#ACCESS" | "USERS" | "ROLES" | "APPROVALS" | "AUDIT"
    Before writing it tidies up: approvals and invites past their date are expired, audit events
    and agent run traces older than 90 days are deleted.
    After writing it sends the rows that depend on access: the Ask catalogue, the notification
    groups, each person's triggers, and who is looking at test data.
    """
    mirror = steps.mirror_writer()
    if mirror is None:
        logger.info("access mirror loop off: TEAMS_EDGE_DYNAMODB_TABLE is not set")
        return
    tracker = ChangeTracker(max_age_seconds=settings.teams_access_sweep_seconds * 20)
    while not stop.is_set():
        try:
            async with async_session() as db:
                await access.expire_approvals(db, now=history.utc_now())
                await access.expire_invites_once(db, now=history.utc_now())
                await db.commit()
                while await access.purge_audit_events(
                        db, now=history.utc_now(), retention_days=settings.teams_audit_retention_days):
                    pass
            # run traces hold questions and answers, so they go after the same kind of retention
            while await steps.TRACES.purge_once(
                    now=history.utc_now(), retention_days=settings.agent_trace_retention_days):
                pass
            # usage records hold no text, so they are kept longer, and go the same way
            while await steps.USAGE_LOG.purge_once(
                    now=history.utc_now(), retention_days=settings.agent_usage_retention_days):
                pass
            # focus subjects describe conversation turns, so they go with the turns' retention
            while await steps.SUBJECTS.purge_once(
                    now=history.utc_now(), retention_days=settings.teams_history_retention_days):
                pass
            # an expired clarification card holds a question's text and can never be used again
            while await steps.CHOICES.purge_once(now=history.utc_now()):
                pass
            # workflow runs and their steps are kept as long as conversation history (owner)
            while await WORKFLOW_ROWS.purge_once(
                    now=history.utc_now(), retention_days=settings.agent_workflow_retention_days):
                pass
            written = await access.sweep_edge_rows(mirror, tracker=tracker)
            logger.debug("access rows written %s", written)
            # the Ask catalogue rides with the access sweep, for the same bound customers (step 18)
            for code in written:
                await ask_mirror.mirror_catalogue(mirror, code, tracker=tracker)
            await groups_mirror.sweep_once(mirror, tracker=tracker)
            # Phase 4: each person's triggers, what they fired today and the channels they may pick
            await triggers_mirror.sweep_once(mirror, tracker=tracker)
            # step 90: who looks at test data, put right within a minute if a switch's write was lost
            await test_mirror.sweep_once(mirror, tracker=tracker)
        except Exception:
            logger.exception("access sweep failed")
        try:
            await asyncio.wait_for(stop.wait(), timeout=settings.teams_access_sweep_seconds)
        except asyncio.TimeoutError:
            pass


async def _publish_executive_home_loop(stop: asyncio.Event) -> None:
    """Rewrite the executive Home (whole customer and each site by period), every five minutes.

    Example, customer "acme":
        edge item   pk="EYE#acme"  sk="EXEC#HOME"  payload=<four periods against the one before>
    Slower than Overview's minute because it reads 30 days of history (step 7d).
    """
    mirror = steps.mirror_writer()
    if mirror is None:
        logger.info("executive home loop off: TEAMS_EDGE_DYNAMODB_TABLE is not set")
        return
    tracker = ChangeTracker(max_age_seconds=settings.teams_exec_home_seconds * 6)
    while not stop.is_set():
        try:
            written = await exec_home.sweep_once(mirror, tracker=tracker, target=settings.teams_fill_rate_target,
                                                 max_sites=settings.teams_max_sites_per_customer)
            logger.debug("executive home written for %s", written)
        except Exception:
            logger.exception("executive home sweep failed")
        try:
            await asyncio.wait_for(stop.wait(), timeout=settings.teams_exec_home_seconds)
        except asyncio.TimeoutError:
            pass


async def _publish_stock_drill_downs_loop(stop: asyncio.Event) -> None:
    """Rewrite the Stock page's drill-downs (items short again and again, receipts by purchase
    order), for the live customers and for the test companies someone is looking at.

    Example, customer "acme" with the site BRI: sk="SITE#BRI#STOCKEXTRA" under pk="EYE#acme".
    A loop of its own (chunk 353) because the drill-downs are optional and each may take up to 45
    seconds: here a slow one delays only other drill-downs, never a Stock page, another customer's
    pages or Overview's minute. The pace comes from stock_extra, which also remembers what every
    writer of these rows last stored, because the time a row may be trusted is worked out from both.
    """
    mirror = steps.mirror_writer()
    if mirror is None:
        logger.info("stock drill-down loop off: TEAMS_EDGE_DYNAMODB_TABLE is not set")
        return
    while not stop.is_set():
        for sweep in (stock_extra.sweep_once, test_pages.sweep_extras):
            try:
                done = await sweep(mirror, max_sites=settings.teams_max_sites_per_customer)
                logger.debug("teams.stock_extra_written by=%s for=%s", sweep.__module__, done)
            except Exception:
                logger.exception("teams.stock_extra_loop_failed by=%s", sweep.__module__)
        try:
            await asyncio.wait_for(stop.wait(), timeout=stock_extra.PASS_SECONDS)
        except asyncio.TimeoutError:
            pass


async def _publish_detail_pages_loop(stop: asyncio.Event) -> None:
    """Rewrite the heavier pages opened from Overview, every five minutes.

    Example, customer "acme" with the site BRI; each page is one edge item under pk="EYE#acme":
        Forecast (step 30)        sk="SITE#BRI#FORECAST"
        Pick releases (step 31)   sk="SITE#BRI#RELEASES"
        Stock (chunk 344)         sk="SITE#BRI#STOCK"
        Deliveries (chunk 357)    sk="SITE#BRI#DELIVERIES" and "SITE#BRI#DELIVERYCUSTOMERS"
        Scanners (chunk 371)      sk="SITE#BRI#SCANNERS"
        All sites (step 34)       sk="SITE#all#SITES"
        Routine reports (step 38) sk="SITE#BRI#REPORTS"
        Health check (chunk 302)  sk="SITE#BRI#CHECKS"
    A loop of its own so a slow read here never delays Overview's minute; each page fails on
    its own, so a broken Forecast still leaves Pick releases fresh.
    """
    mirror = steps.mirror_writer()
    if mirror is None:
        logger.info("detail page loop off: TEAMS_EDGE_DYNAMODB_TABLE is not set")
        return
    tracker = ChangeTracker(max_age_seconds=settings.teams_detail_seconds * 6)
    while not stop.is_set():
        for page in (forecast_detail, releases_detail, stock_page, deliveries_page, scanners_page):
            try:
                written = await page.sweep_once(mirror, tracker=tracker, max_sites=settings.teams_max_sites_per_customer)
                logger.debug("teams.detail_written page=%s customers=%s", page.ROW_TYPE, written)
            except Exception:
                logger.exception("teams.detail_sweep_failed page=%s", page.ROW_TYPE)
        try:
            written = await all_sites.sweep_once(mirror, tracker=tracker, max_sites=settings.teams_max_sites_per_customer,
                                                 target=settings.teams_fill_rate_target)
            logger.debug("teams.detail_written page=%s customers=%s", all_sites.ROW_TYPE, written)
        except Exception:
            logger.exception("teams.detail_sweep_failed page=%s", all_sites.ROW_TYPE)
        # step 38: the routine library's reports, per site and for all, beside the pages
        try:
            written = await routine_reports.sweep_once(mirror, tracker=tracker, max_sites=settings.teams_max_sites_per_customer,
                                                       target=settings.teams_fill_rate_target)
            logger.debug("teams.detail_written page=%s customers=%s", routine_reports.ROW_TYPE, written)
        except Exception:
            logger.exception("teams.detail_sweep_failed page=%s", routine_reports.ROW_TYPE)
        # chunk 302: the checks of the Health check page, per site and for all, beside the pages
        try:
            written = await site_checks.sweep_once(mirror, tracker=tracker, max_sites=settings.teams_max_sites_per_customer,
                                                   target=settings.teams_fill_rate_target,
                                                   share_limit=settings.teams_provisional_share)
            logger.debug("teams.detail_written page=%s customers=%s", site_checks.ROW_TYPE, written)
        except Exception:
            logger.exception("teams.detail_sweep_failed page=%s", site_checks.ROW_TYPE)
        try:
            await asyncio.wait_for(stop.wait(), timeout=settings.teams_detail_seconds)
        except asyncio.TimeoutError:
            pass


async def _publish_floor_loop(stop: asyncio.Event) -> None:
    """Rewrite the Floor page (chunk 426) of each site in TEAMS_FLOOR_SITES when new lines were folded
    for its customer, and once a minute when none were (chunk 427).

    Example, "acme:BRI": SITE#BRI#FLOOR, FLOORTONIGHT, FLOORLASTNIGHT, FLOORORDERS and FLOORLASTORDERS
    under the enabled company; last night's rows stay the same, so they are written once.
    A loop of its own because the first pass reads weeks of logs, which must not delay Overview.
    """
    mirror = steps.mirror_writer()
    floors = floor_page.floor_sites_of(settings.teams_floor_sites)
    if mirror is None or not floors:
        logger.info("floor loop off: TEAMS_EDGE_DYNAMODB_TABLE or TEAMS_FLOOR_SITES is not set")
        return
    # a row must be written again well before its hour on the edge is over
    tracker = ChangeTracker(max_age_seconds=1800)

    async def pause(seconds: float) -> bool:
        try:
            await asyncio.wait_for(stop.wait(), timeout=seconds)
        except asyncio.TimeoutError:
            pass
        return stop.is_set()

    while not stop.is_set():
        # Chunk 427: the marks are read before the pass, so lines folded while it runs start the next
        began, seen = time.monotonic(), await floor_pacing.marks_or_none(floors)
        for sweep in (floor_page.sweep_once, test_pages.sweep_floors):
            try:
                written = await sweep(mirror, floors=floors, tracker=tracker)
                logger.debug("teams.floor_written by=%s for=%s", sweep.__module__, written)
            except Exception:
                logger.exception("teams.floor_sweep_failed by=%s", sweep.__module__)
        await floor_pacing.wait_for_next_pass(
            seen, began=began, read_marks=partial(floor_pacing.newest_marks, floors), pause=pause, clock=time.monotonic,
            shortest=settings.teams_floor_min_seconds, longest=settings.teams_floor_seconds,
            watch=settings.teams_floor_watch_seconds)


async def _keep_floor_nights_loop(stop: asyncio.Event) -> None:
    """Keep the nights before last night of each site in TEAMS_FLOOR_SITES (chunk 430), so a
    delivery number opens its delivery on the Floor for TEAMS_FLOOR_EARLIER_NIGHTS nights back.

    Example, "acme:BRI" with ten nights kept: SITE#BRI#FLOORNIGHT#<day> and SITE#BRI#FLOORORDERS#<day>
    for nine days, under the enabled company; all built at the start, one more after each noon,
    and all again every six hours for lines that arrive days late.
    A loop of its own because that first build reads weeks of logs, and tonight's floor, which is
    written again every few seconds, must not wait for a night that is over.
    """
    mirror = steps.mirror_writer()
    floors = floor_page.floor_sites_of(settings.teams_floor_sites)
    if mirror is None or not floors or settings.teams_floor_earlier_nights <= 1:
        logger.info("floor nights loop off: no edge table, no TEAMS_FLOOR_SITES, or one night kept")
        return
    # a finished night's rows live two days on the edge; an unchanged one is written again once a day
    tracker = ChangeTracker(max_age_seconds=floor_nights.REWRITE_SECONDS)
    while not stop.is_set():
        for sweep in (floor_nights.sweep_once, test_pages.sweep_floor_nights):
            try:
                looked = await sweep(mirror, floors=floors, tracker=tracker)
                logger.debug("teams.floor_nights_looked by=%s for=%s", sweep.__module__, looked)
            except Exception:
                logger.exception("teams.floor_nights_sweep_failed by=%s", sweep.__module__)
        try:
            await asyncio.wait_for(stop.wait(), timeout=settings.teams_floor_nights_seconds)
        except asyncio.TimeoutError:
            pass


async def _run_advisory_agents_loop(stop: asyncio.Event) -> None:
    """Run the advisory agents that are due and publish what they found, every 30 seconds.

    Example, customer "acme" at 10:00 when the Delivery agent (every 5 min) is due:
        the agent reads the at-risk board and opens, refreshes or clears advisories in Postgres
        a new HIGH advisory is announced once to the notification groups that take it
        edge item   pk="EYE#acme"  sk="ADVISORIES"  payload=<the open advisories>
    At 10:00:30 no agent is due, so the tick does nothing (step 9).
    """
    mirror = steps.mirror_writer()
    if mirror is None:
        logger.info("advisories loop off: TEAMS_EDGE_DYNAMODB_TABLE is not set")
        return
    tracker = ChangeTracker(max_age_seconds=settings.teams_advisories_tick_seconds * 20)
    while not stop.is_set():
        try:
            ran = await advisories_runner.sweep_once(mirror, tracker=tracker, enqueue=notifications.enqueue)
            if any(ran.values()):
                logger.info("advisory agents ran %s", ran)
        except Exception:
            logger.exception("advisories tick failed")
        try:
            await asyncio.wait_for(stop.wait(), timeout=settings.teams_advisories_tick_seconds)
        except asyncio.TimeoutError:
            pass


async def _run_due_tasks_loop(stop: asyncio.Event) -> None:
    """Fire the reminders and schedules that are due and hand their notifications on, every 30 s.

    Example, person u-1 of "acme" has the schedule "weekdays 09:00: how many picks are open?":
        09:00    the question is answered as u-1 and the run is written to the ledger
        then     queued bell notifications are posted to the edge
        edge item   pk="EYE#acme"  sk="USER#u-1#TASKS"  payload=<their tasks and what is next>
    Once a minute every person's task row is rewritten; once an hour runs older than 30 days
    are deleted (steps 10 and 15).
    """
    mirror = steps.mirror_writer()
    if mirror is None:
        logger.info("tasks loop off: TEAMS_EDGE_DYNAMODB_TABLE is not set")
        return
    tracker = ChangeTracker(max_age_seconds=settings.teams_tasks_tick_seconds * 20)
    # without the edge's address there is nobody to hand a notification to; they stay queued
    bell_url = bell.notifications_url(settings.teams_edge_answers_url)
    bell_poster = (bell.HttpBellPoster(bell_url, settings.teams_edge_shared_secret)
                   if bell_url and settings.teams_edge_shared_secret else None)
    last_sweep = 0.0
    last_purge = 0.0
    # a workflow routine (chunk 418, the weekly review) runs its workflow instead of a question
    weekly_review_routine = WeeklyReviewRoutine(async_session)
    while not stop.is_set():
        try:
            fired = await tasks_runner.tick(mirror, run_query=steps.run_task_query, enqueue=notifications.enqueue,
                                            run_workflow=weekly_review_routine,
                                            tracker=tracker, catch_up_hours=settings.teams_tasks_catch_up_hours)
            if any(fired.values()):
                logger.info("tasks fired %s", fired)
            # the bell: what the runs just queued is handed to the edge (program step 3)
            if bell_poster is not None:
                await bell.deliver_pending(bell_poster)
            if asyncio.get_running_loop().time() - last_sweep >= 60:
                await tasks_mirror.sweep_once(mirror, tracker=tracker)
                # MCP writes left unclear by a stopped process or a lost answer (chunk 418)
                await sweep_due_writes(async_session)
                last_sweep = asyncio.get_running_loop().time()
            # step 15: the run ledger keeps 30 days; once an hour the older rows go
            if asyncio.get_running_loop().time() - last_purge >= 3600:
                gone = await tasks_runner.purge_once(retention_days=settings.teams_task_runs_retention_days)
                if gone:
                    logger.info("task runs purged count=%s", gone)
                last_purge = asyncio.get_running_loop().time()
        except Exception:
            logger.exception("tasks tick failed")
        try:
            await asyncio.wait_for(stop.wait(), timeout=settings.teams_tasks_tick_seconds)
        except asyncio.TimeoutError:
            pass


SITES_SWEEP_SECONDS = 900.0


async def _check_due_watches_loop(stop: asyncio.Event) -> None:
    """Check the watches that are due and publish each person's watchlist, every 30 seconds.

    Example, person u-1 of "acme" watches route BRI04:
        the route goes from on_track to at_risk -> one watch event, shown as an alert
        edge item   pk="EYE#acme"  sk="USER#u-1#WATCHES"  payload=<their watches and changes>
    Once a minute: every watch row, "WATCHABLES" (what can be watched) and "USER#u-1#PREFS".
    Every 15 minutes: the Admin tab's "SITES#ADMIN" and "COMPANIES" rows, kept rare because that
    read takes about a second on a busy customer (step 14).
    """
    mirror = steps.mirror_writer()
    if mirror is None:
        logger.info("watches loop off: TEAMS_EDGE_DYNAMODB_TABLE is not set")
        return
    tracker = ChangeTracker(max_age_seconds=settings.teams_watches_tick_seconds * 20)
    last_sweep = 0.0
    # the Admin tab's Sites row (program step 4): its pairs come from the data, read every
    # quarter of an hour because that read is about a second on a busy customer
    sites_tracker = ChangeTracker(max_age_seconds=6 * 3600)
    last_sites = 0.0
    while not stop.is_set():
        try:
            if asyncio.get_running_loop().time() - last_sites >= SITES_SWEEP_SECONDS:
                await access.sweep_site_rows(mirror, tracker=sites_tracker)
                # the Companies row (chunk 278): discovery and the Admin's list, same cadence
                await access.sweep_company_rows(mirror, tracker=sites_tracker)
                last_sites = asyncio.get_running_loop().time()
            events = await watch_runner.sweep_once(mirror, tracker=tracker)
            if any(events.values()):
                logger.info("watch events %s", events)
            if asyncio.get_running_loop().time() - last_sweep >= 60:
                await watch_mirror.sweep_once(mirror, tracker=tracker)
                # each person's preferences row too (program step 2): it moves without a
                # command when an Admin changes their sites or role
                await preferences.sweep_once(mirror, tracker=tracker)
                last_sweep = asyncio.get_running_loop().time()
        except Exception:
            logger.exception("watches tick failed")
        try:
            await asyncio.wait_for(stop.wait(), timeout=settings.teams_watches_tick_seconds)
        except asyncio.TimeoutError:
            pass


async def _amain() -> None:
    """Build the queue worker and run it beside the nine background loops until a stop signal.

    (SIGTERM from systemd) -> every loop ends its current pass, questions in flight are
    finished, the database pool is closed ; (a required setting is empty) -> SystemExit
    """
    setup_logging()
    queue_url = _require(settings.teams_sqs_queue_url, "TEAMS_SQS_QUEUE_URL")
    poster = HttpAnswerPoster(_require(settings.teams_edge_answers_url, "TEAMS_EDGE_ANSWERS_URL"),
                              _require(settings.teams_edge_shared_secret, "TEAMS_EDGE_SHARED_SECRET"))
    sqs = boto3.client("sqs", region_name=settings.teams_aws_region,
                       endpoint_url=settings.teams_aws_endpoint_url or None)
    consumer = TeamsQuestionConsumer(
        sqs=sqs, queue_url=queue_url, poster=poster, ledger=TeamsRunLedger(),
        # The production handler: the worker calls its `answer(job)` once per question
        # (`TeamsQuestionHandler.answer` in app/teams_question_steps.py).
        question_handler=TeamsQuestionHandler(),
        concurrency=settings.teams_consumer_concurrency,
        visibility_seconds=settings.teams_sqs_visibility_seconds, wait_seconds=settings.teams_sqs_wait_seconds,
        run_timeout_seconds=settings.analytics_agent_run_timeout_seconds)

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, stop.set)
        except NotImplementedError:
            pass
    try:
        await asyncio.gather(consumer.run_forever(stop), _sync_teams_bindings_loop(stop),
                             _publish_overview_loop(stop), _purge_old_history_loop(stop),
                             _sync_access_rows_loop(stop), _publish_executive_home_loop(stop),
                             _run_advisory_agents_loop(stop), _run_due_tasks_loop(stop),
                             _check_due_watches_loop(stop), _publish_detail_pages_loop(stop),
                             _publish_stock_drill_downs_loop(stop), _publish_floor_loop(stop),
                             _keep_floor_nights_loop(stop))
    finally:
        await engine.dispose()


def main() -> None:
    asyncio.run(_amain())


if __name__ == "__main__":
    main()
