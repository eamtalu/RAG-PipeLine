"""Teams question consumer entrypoint: `python -m app.teams_consumer`.

Its own process, next to the web tier and the singleton background worker. Unlike the worker it may
run as several copies (one per machine, or several per machine): SQS delivers each message to one
consumer, and the edge's job store makes answer delivery idempotent, so copies never need to
coordinate. Scale by starting another instance.

This file is only the startup: `_amain` builds the queue worker and starts it beside the background
loops below. How one question is answered is in `app/services/teams/consumer.py` (the queue worker)
and `app/services/teams/teams_question_steps.py` (the steps it calls).
"""

import asyncio
import functools
import logging
import signal

import boto3

from app.background import setup_logging
from app.config.database import async_session, engine
from app.services import access, preferences
from app.services.advisories import runner as advisories_runner
from app.services.ask import mirror as ask_mirror
from app.services.checks import site_checks
from app.services.groups import mirror as groups_mirror
from app.services.notifications import dispatcher as notifications
from app.services.tasks import mirror as tasks_mirror
from app.services.tasks import runner as tasks_runner
from app.services.teams import all_sites, bell, exec_home, forecast_detail, history, releases_detail, routine_reports
from app import teams_question_steps as steps
from app.services.teams.commands import run_command
from app.services.teams.consumer import HttpAnswerPoster, TeamsQuestionConsumer
from app.services.teams.home_snapshot import build_writer_from_settings
from app.services.teams.home_snapshot import sweep_once as snapshot_sweep_once
from app.services.teams.mirror import ChangeTracker, build_mirror_writer_from_settings
from app.services.test_mode import mirror as test_mirror
from app.services.test_mode import pages as test_pages
from app.services.triggers import mirror as triggers_mirror
from app.services.watchlist import mirror as watch_mirror
from app.services.watchlist import runner as watch_runner
from app.settings import settings

logger = logging.getLogger(__name__)


async def _history_loop(stop: asyncio.Event) -> None:
    """Purge turns older than the retention (step 6), a batch at a time, every hour."""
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


async def _sweep_loop(stop: asyncio.Event) -> None:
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


async def _snapshot_loop(stop: asyncio.Event) -> None:
    """The Teams tab's Home numbers, rewritten every minute per bound customer (chunk 127)."""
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
    if not value:
        raise SystemExit(f"{name} must be set to run the Teams consumer")
    return value


async def _access_loop(stop: asyncio.Event) -> None:
    """Rewrite the access rows for the edge every minute, expire old approvals, purge old audit."""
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


async def _exec_loop(stop: asyncio.Event) -> None:
    """The executive Home (step 7d), rewritten every few minutes per bound customer."""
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


async def _detail_loop(stop: asyncio.Event) -> None:
    """The Forecast (step 30) and Pick releases (step 31) pages opened from Overview, and Overview's
    all-sites view (step 34) and the routine library's reports (step 38), rewritten every five minutes, on a loop of its own so a slow or failing
    read here never delays or breaks Overview's minute; each sweep fails on its own."""
    mirror = steps.mirror_writer()
    if mirror is None:
        logger.info("detail page loop off: TEAMS_EDGE_DYNAMODB_TABLE is not set")
        return
    tracker = ChangeTracker(max_age_seconds=settings.teams_detail_seconds * 6)
    while not stop.is_set():
        for page in (forecast_detail, releases_detail):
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


async def _advisories_loop(stop: asyncio.Event) -> None:
    """The agents of the Advisories tab (step 9): every tick runs whichever agent is due per bound
    customer, announces new HIGH advisories, and rewrites the ADVISORIES row."""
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


async def _tasks_loop(stop: asyncio.Event) -> None:
    """The reminders and schedules (step 10): every tick fires what is due, checks the condition
    schedules, and rewrites the task rows of the people touched; once a minute every task row."""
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
    while not stop.is_set():
        try:
            fired = await tasks_runner.tick(mirror, run_query=steps.run_task_query, enqueue=notifications.enqueue,
                                            tracker=tracker, catch_up_hours=settings.teams_tasks_catch_up_hours)
            if any(fired.values()):
                logger.info("tasks fired %s", fired)
            # the bell: what the runs just queued is handed to the edge (program step 3)
            if bell_poster is not None:
                await bell.deliver_pending(bell_poster)
            if asyncio.get_running_loop().time() - last_sweep >= 60:
                await tasks_mirror.sweep_once(mirror, tracker=tracker)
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


async def _watches_loop(stop: asyncio.Event) -> None:
    """The watchlist (step 14): every tick checks the watches whose cadence is due and rewrites the
    rows of the people touched; once a minute every watch row and the customer's watchable things."""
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
    setup_logging()
    queue_url = _require(settings.teams_sqs_queue_url, "TEAMS_SQS_QUEUE_URL")
    poster = HttpAnswerPoster(_require(settings.teams_edge_answers_url, "TEAMS_EDGE_ANSWERS_URL"),
                              _require(settings.teams_edge_shared_secret, "TEAMS_EDGE_SHARED_SECRET"))
    sqs = boto3.client("sqs", region_name=settings.teams_aws_region,
                       endpoint_url=settings.teams_aws_endpoint_url or None)
    consumer = TeamsQuestionConsumer(
        sqs=sqs, queue_url=queue_url, poster=poster,
        concurrency=settings.teams_consumer_concurrency,
        visibility_seconds=settings.teams_sqs_visibility_seconds, wait_seconds=settings.teams_sqs_wait_seconds,
        run_timeout_seconds=settings.analytics_agent_run_timeout_seconds,
        # the steps of one question, in the order the worker calls them (teams_question_steps.py)
        claim_run=steps.claim_run, resolve_customer=steps.resolve_customer,
        run_command=functools.partial(run_command, run_query=steps.run_task_query),
        check_access=steps.check_access, test_view_of=steps.view_of_test_data,
        load_history=steps.load_history, progress_factory=steps.progress_factory,
        run_agent=steps.run_agent, read_freshness=steps.read_freshness,
        record_exchange=steps.record_exchange, finish_run=steps.finish_run)

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, stop.set)
        except NotImplementedError:
            pass
    try:
        await asyncio.gather(consumer.run_forever(stop), _sweep_loop(stop), _snapshot_loop(stop),
                             _history_loop(stop), _access_loop(stop), _exec_loop(stop),
                             _advisories_loop(stop), _tasks_loop(stop), _watches_loop(stop), _detail_loop(stop))
    finally:
        await engine.dispose()


def main() -> None:
    asyncio.run(_amain())


if __name__ == "__main__":
    main()
