"""Teams question consumer entrypoint: `python -m app.teams_consumer`.

Its own process, next to the web tier and the singleton background worker. Unlike the worker it may
run as several copies (one per machine, or several per machine): SQS delivers each message to one
consumer, and the edge's job store makes answer delivery idempotent, so copies never need to
coordinate. Scale by starting another instance.
"""

import asyncio
import functools
import logging
from decimal import Decimal
import signal
from datetime import datetime, timedelta, timezone

import boto3

from app.agent.contracts import AgentRequest, ConversationType, Principal
from app.agent.capabilities.registry import ToolRegistry
from app.agent.gateway import run_request
from app.agent.profiles import load_profile
from app.agent.router.router import ModelRouter
from app.agent.runtime.grounded import GroundedAgent
from app.background import setup_logging
from app.config.database import async_session, engine
from app.persistence.repositories.customer_repository import CustomerRepository
from app.persistence.repositories.teams_repository import TeamsBindingRepository, TeamsConversationRepository
from app.services.agent_runs import claims
from app.services.agent_runs.claims import Claim
from app.services.agent_quotas.admission import PostgresAdmission, QuotaLimits
from app.services.agent_traces.store import PostgresTraceStore
from app.services.agent_usage.store import PostgresUsageStore
from app.services.analytics_agent.namespaces import (actions_namespace, analytics_namespace, logs_namespace,
                                                     presentation_namespace)
from app.services.logspace_agent.namespaces import logspace_namespace
from app.services.teams.commands import run_command
from app.services.teams.consumer import HttpAnswerPoster, TeamsQuestionConsumer
from app.services.teams.contracts import AnswerPayload, QuestionJob
from app.services.teams.home_snapshot import build_writer_from_settings
from app.services.teams.home_snapshot import sweep_once as snapshot_sweep_once
from app.services.teams.mirror import ChangeTracker, build_mirror_writer_from_settings
from app.services.teams.freshness import freshness_for
from app.services import access, scoped_data
from app.services.ask import mirror as ask_mirror
from app.services.advisories import runner as advisories_runner
from app.services import preferences
from app.services.watchlist import ask_hooks
from app.services.watchlist import mirror as watch_mirror
from app.services.watchlist import runner as watch_runner
from app.services.groups import mirror as groups_mirror
from app.services.triggers import mirror as triggers_mirror
from app.services.groups import store as groups_store
from app.services.teams import bell
from app.services.notifications import dispatcher as notifications
from app.services.tasks import mirror as tasks_mirror
from app.services.tasks import scope as routine_scope
from app.services.tasks import runner as tasks_runner
from app.services.teams import all_sites, exec_home, forecast_detail, history, releases_detail, routine_reports
from app.services.checks import site_checks
from app.services.test_mode import mirror as test_mirror
from app.services.test_mode import pages as test_pages
from app.services.test_mode import store as test_store
from app.services.teams.memory import ConversationMemory
from app.services.teams.progress import ProgressReporter
from app.settings import settings

logger = logging.getLogger(__name__)


# This process's registry: every namespace, so the profile's list and the clash rule mean the
# same here as in the API; the runners open their own sessions on the app pool.
_REGISTRY = ToolRegistry([logs_namespace(), analytics_namespace(), logspace_namespace(),
                          presentation_namespace(settings.analytics_agent_presentation),
                          actions_namespace(settings.analytics_agent_presentation)])
# Where the gateway stores each run's redacted trace (agent_traces), in its own short session.
_TRACES = PostgresTraceStore(async_session)
# Admission before any model call: shared counters every consumer and web process changes.
_ADMISSION = PostgresAdmission(async_session, QuotaLimits.from_settings())
# One router per process: it holds the providers' breakers and bulkheads for every run here.
_ROUTER = ModelRouter()
# Where every run's model calls are summed per tenant and day (usage_daily).
_USAGE = PostgresUsageStore(async_session)


def _conversation_type(source: str) -> ConversationType:
    """The kind of conversation a job came from; both doors are one person today.

    >>> _conversation_type("tab"), _conversation_type("bot")
    ('personal', 'personal')
    """
    return "personal"  # "group" and "channel" arrive when the edge sends them (contract v3)


def framed_question(job: QuestionJob) -> str:
    r"""The question as the agent reads it: the person's words, and the context the page sent.

    >>> framed_question(QuestionJob(job_id="j", tenant_id="t", customer_code="c", conversation_id="c",
    ...                 sender_object_id="u", question="Why is this empty?", context={"advisory_id": "a-1"}))
    'Why is this empty?\n\n(About advisory a-1: call explain_advisory with this id first.)'
    >>> framed_question(QuestionJob(job_id="j", tenant_id="t", customer_code="c", conversation_id="c",
    ...                 sender_object_id="u", question="How many?"))
    'How many?'
    >>> framed_question(QuestionJob(job_id="j", tenant_id="t", customer_code="c", conversation_id="c",
    ...                 sender_object_id="u", question="85", context={"choice": {"question": "At what level?"}}))
    '85\n\n(This answers your question "At what level?": carry on with what you were doing, using this answer; do not ask it again.)'
    """
    advisory_id = (job.context or {}).get("advisory_id")
    if advisory_id:
        return f"{job.question}\n\n(About advisory {advisory_id}: call explain_advisory with this id first.)"
    choice = (job.context or {}).get("choice")
    if isinstance(choice, dict) and choice.get("question"):
        return (f"{job.question}\n\n(This answers your question \"{str(choice['question'])[:200]}\": carry on with "
                "what you were doing, using this answer; do not ask it again.)")
    return job.question


def _is_question(job: QuestionJob) -> bool:
    """Whether a job is a person's own question, not a routine's run (step 90: only a question
    follows the asker into test data; a routine of theirs keeps running on live data).

    >>> _is_question(QuestionJob(job_id="j1", tenant_id="t", customer_code="c", conversation_id="c",
    ...                          sender_object_id="u", question="q", source="tab"))
    True
    """
    return _trigger(job) == "ask"


async def _test_view_of(job: QuestionJob) -> tuple[str, str] | None:
    """(test space, label) when the asker of a question looks at test data, else None (step 90).

    (Admin in Test on acme-test 940, a question) -> ("acme-test", "Test · 940") ; (a routine run) -> None
    """
    if not _is_question(job) or job.command is not None:
        return None
    async with async_session() as db:
        record = await access.access_record_for(db, job.customer_code, job.sender_object_id)
        if not test_store.may_switch(record):
            return None
        view = await test_store.view_for(db, job.customer_code, job.sender_object_id)
    return (view.space, view.label) if view else None


async def _asker(job: QuestionJob, within=None) -> tuple[access.AccessRecord | None, scoped_data.DataScope]:
    """The asker's record as it is now and the data it lets them read; no record reads nothing.
    `within` (a group's sites) cuts that down further, for an answer that is posted to a group.

    (u-7, supervisor of BRI) -> (record, DataScope(sites=("BRI",))) ;
    (an Admin's question on BRI) -> (record, DataScope(sites=("BRI",))) ;
    (an all-sites owner, within the group "BRI · Stock") -> (record, DataScope(sites=("BRI",))) ;
    (no user row) -> (None, a scope with no sites)
    """
    async with async_session() as db:
        record = await access.access_record_for(db, job.customer_code, job.sender_object_id)
        # Step 1: Build the base scope the record gives, because a person's own question follows
        # them into test data (step 90: the linked test space and the chosen company only) while a
        # routine of theirs keeps running on live data, each site resolved to its pairs (chunk 223)
        test = await test_store.scope_for(db, record, job.customer_code) if _is_question(job) else None
        base = test if test is not None else await scoped_data.scope_for(db, record,
                                                                         customer_code=job.customer_code)
        # Step 2: Cut it down by every rule that applies to this run, in order, so that a new
        # limit is one more rule in `_narrowings` instead of another branch here
        scope = await scoped_data.apply_narrowings(db, base, _narrowings(job, within, is_test=test is not None))
    return record, scope


def _narrowings(job: QuestionJob, within, *, is_test: bool) -> tuple[scoped_data.ScopeNarrowing, ...]:
    """The rules that cut the asker's base scope down for this run, in the order they apply.

    (a routine posted to the group "BRI · Stock") -> (SitesNarrowing BRI,) ;
    (a question on LON, in Test) -> (SelectedSiteNarrowing LON, with the Test reason,) ;
    (a routine to its owner) -> ()
    """
    rules: list[scoped_data.ScopeNarrowing] = []
    # Step 1: What is posted to a channel is read by people nobody checked one by one, so it
    # stays inside the group's sites as well as the owner's own (program step 3)
    if within is not None:
        rules.append(scoped_data.SitesNarrowing(within.all_sites, tuple(within.site_ids)))
    # Step 2: A person's own question reads only the site selected in the context bar (owner,
    # 7 Dec 2026), because the answer is shown under that site; a routine keeps its saved sites
    if _is_question(job):
        reason = test_store.SITE_NOT_IN_COMPANY if is_test else scoped_data.OUTSIDE_YOUR_SITES
        rules.append(scoped_data.SelectedSiteNarrowing(job.site_id, outside_reason=reason))
    return tuple(rules)


async def _data_scope(job: QuestionJob) -> scoped_data.DataScope:
    """The data the asker may read: (u-7, supervisor of BRI) -> DataScope(sites=("BRI",))."""
    return (await _asker(job))[1]


def _access_facts(record: access.AccessRecord | None, scope: scoped_data.DataScope,
                  job: QuestionJob) -> dict | None:
    """What the trace keeps about who asked: the role, the scope and the check, as they are now.

    (supervisor of BRI) -> {"role": "supervisor", "site_ids": ["BRI"], "capability": "ask", ...} ;
    (an Admin on a site that does not exist) -> {..., "site_ids": [], "closed_reason": "this site is..."} ;
    (no record) -> None
    """
    if record is None:
        return None
    return {"role": record.role_code, "all_sites": scope.all_sites,
            "site_ids": list(scope.site_ids), "categories": list(scope.categories),
            "closed_reason": scope.closed_reason,
            "capability": "ask", "outcome": access.decide(record, "ask", job.site_id).outcome}


def _trigger(job: QuestionJob) -> str:
    """What started the run, for the trace: a routine's job id says so, anything else is a question.

    (job "task-7-1764072000") -> "routine" ; (job "j1") -> "ask"
    """
    return "routine" if job.job_id.startswith("task-") else "ask"


async def _run_agent(job: QuestionJob, history: list[dict], progress=None) -> dict:
    """One Teams question answered under a context built from the job; the legacy result dict.

    (job for acme by u-7, earlier turns) -> {"answer", "stop_reason", "tool_calls", ...}
    """
    return (await _run_agent_traced(job, history, progress))[0]


async def _run_agent_traced(job: QuestionJob, history: list[dict],
                            progress=None, within=None) -> tuple[dict, str | None]:
    """The answer as `_run_agent` gives it, with the trace id of the run that produced it.

    (a question the model answered) -> ({"answer": ...}, "9f3c...") ;
    (one answered before the model, as "what can I ask") -> ({"answer": ...}, None)
    """
    # Step 0: Two kinds of message never need the model (step 18): "what can I ask" is answered from
    # the catalogue for the asker's record, and a slash command is turned into the words the model
    # reads, or answered with the commands the asker may use
    text, direct = await _before_the_model(job, within)
    if direct is not None:
        return direct, None
    # Step 1: Build the request from the job, so that who asked and where is fixed before any
    # model runs; the gateway builds the context and the runtime never reads settings.
    # The asker's sites become the limit every data tool reads within (step 45), and the model is
    # told of a limit so that it names it instead of answering "no data" for another site.
    record, data_scope = await _asker(job, within)
    request = AgentRequest(
        request_id=job.job_id, tenant=job.customer_code,
        principal=Principal(tenant=job.customer_code, object_id=job.sender_object_id,
                            display_name=job.sender_name,
                            roles=(record.role_code,) if record is not None else ()),
        profile="analytics", text="\n\n".join(part for part in (text, data_scope.note) if part),
        conversation_id=job.conversation_id,
        conversation_type=_conversation_type(job.source), site_id=job.site_id,
        data_scope=data_scope, access=_access_facts(record, data_scope, job),
        trigger=_trigger(job))
    # Step 2: Name the profile; it lists its namespaces, and the registry binds their tools.
    runtime = GroundedAgent(job.customer_code, profile=load_profile("analytics"),
                            registry=_REGISTRY, router=_ROUTER)
    result = await run_request(request, runtime=runtime, prior_turns=tuple(history),
                               trace_store=_TRACES, admission=_ADMISSION, usage_store=_USAGE,
                               on_event=progress.on_event if progress is not None else None)
    # Step 3: Mark the answer's entities as watched or not and add the one suggestion the
    # watchlist's rules allow (step 14c); a failure here never costs the answer
    return await ask_hooks.decorate_safely(result.to_legacy_dict(), job), result.trace_id or None


def _direct_answer(text: str, blocks: list[dict]) -> dict:
    """A result dict the consumer treats like the agent's, for an answer that needed no model.

    >>> sorted(_direct_answer("Pick a topic", [{"type": "topics", "topics": []}]))[:3]
    ['answer', 'blocks', 'evidence']
    """
    return {"answer": text, "stop_reason": "end_turn", "tool_calls": [], "iterations": 0, "retries": 0,
            "model": "catalogue", "evidence": None, "evidence_data": None, "withheld_figures": [], "blocks": blocks}


async def _before_the_model(job: QuestionJob, within=None) -> tuple[str, dict | None]:
    """The words the model reads, or a direct answer: the catalogue for "what can I ask", the
    commands for a slash the asker may not use, the framed words for a slash they may. `within`
    (a group's sites) keeps a report command inside the channel it is posted to (chunk 285).

    ("What can I ask you about?") -> ("…", the topics answer) ; ("/graph fill rate") -> ("Show fill rate as a chart", None) ;
    ("How many deliveries?") -> (the framed question, None)
    """
    from app.services.ask import catalogue, slash

    question = job.question or ""
    if not (slash.parse(question) or catalogue.is_capability_question(question)):
        return framed_question(job), None
    async with async_session() as db:
        record = await access.access_record_for(db, job.customer_code, job.sender_object_id)
    if catalogue.is_capability_question(question):
        text, block = catalogue.capability_answer(record)
        return question, _direct_answer(text, [block])
    resolved = slash.resolve(question, record)
    if resolved is not None and resolved.report_command is not None:
        # step 39: /brief and /review are the routine library's reports, answered without the model
        from app.services.ask import briefs
        # The report reads inside the asker's own scope (chunk 279), as every Ask tool does, so
        # it holds one company's rows and none that name no company; a routine sent to a
        # group's channel reads inside the group's sites as well (chunk 285)
        _, scope = await _asker(job, within)
        if scope.is_closed:
            return question, _direct_answer(f"No figures to report: {scope.closed_reason}.", [])
        # the consumer's own database user, as before this chunk; only the scope is added
        async with scoped_data.open_session(async_session, scope) as db:
            text, blocks = await briefs.answer(db, resolved.report_command, job.customer_code, job.site_id,
                                               record, scope=scope)
        return question, _direct_answer(text, blocks)
    if resolved is not None and resolved.answer is not None:
        return question, _direct_answer(resolved.answer, [])
    return resolved.text if resolved is not None else framed_question(job), None


async def _load_history(job: QuestionJob, *, test_label: str | None = None) -> list[dict]:
    """The earlier turns of the job's conversation the model may read: its mode's (step 90), and
    within the same narrowed scope the question reads its data in (chunk 319).

    (LON turn, then a question on BRI) -> the BRI turns only ; (All sites) -> visible sites' and
    All sites turns ; (Supervisor of BRI on LON, a closed scope) -> []
    """
    # Step 1: Build the scope exactly as the run does, so the history follows the selected site
    # and the person's access as they are now, never as they were when a turn was asked
    _, scope = await _asker(job)
    # Step 2: Read only the turns that scope covers
    async with async_session() as db:
        return await ConversationMemory(db, max_turns=settings.teams_history_turns).history(
            job.conversation_id, job.customer_code, test_label=test_label,
            sites=scoped_data.history_within(scope))


async def _read_freshness(customer_code: str) -> dict:
    """When the customer's figures are from and whether they are still moving, for the answer's stamp.

    ("tmp-live" with unsealed share 0.3) -> {"data_as_of": <watermark>, "provisional": True}
    """
    async with async_session() as db:
        fresh = await freshness_for(db, customer_code, threshold=Decimal(str(settings.teams_provisional_share)))
    return {"data_as_of": fresh.data_as_of, "provisional": fresh.provisional}


async def _record_exchange(job: QuestionJob, payload: AnswerPayload) -> None:
    """Store the exchange for the agent's memory and the history, then mirror the history rows.

    (job j1 by u-7, payload) -> two turn rows ; USER#u-7#HISTORY and USER#u-7#TURN#j1 rewritten
    """
    now = history.utc_now()
    async with async_session() as db:
        await ConversationMemory(db, max_turns=settings.teams_history_turns).record(
            job.conversation_id, job.customer_code, question=job.question, answer=payload.answer,
            job_id=job.job_id, details=history.details_from(job, payload))
        # the thread's header: created on the first question, bumped on every later one (step 6b)
        await TeamsConversationRepository(db).touch_conversation(
            job.customer_code, job.conversation_id, sender_object_id=job.sender_object_id,
            title=job.question, site_id=job.site_id, now=now)
        # the mirror is a nicety: a failed write is logged, the answer is already stored and posted
        mirror = _mirror_writer()
        if mirror is None:
            return
        try:
            await history.mirror_turn(mirror, job, payload, now=now)
            await history.mirror_user_history(
                db, mirror, job.customer_code, job.sender_object_id, now=now,
                retention_days=settings.teams_history_retention_days,
                limit=settings.teams_history_entries)
        except Exception:
            logger.exception("teams.history_mirror_failed job=%s", job.job_id)


_MIRROR: list = []  # the one mirror writer of this process, built on first use


def _mirror_writer():
    if not _MIRROR:
        _MIRROR.append(build_mirror_writer_from_settings())
    return _MIRROR[0]


def _progress_factory(job: QuestionJob):
    """A reporter writing the job's progress row, or None on an edge with no mirror table."""
    mirror = _mirror_writer()
    return ProgressReporter(mirror, job.customer_code, job.job_id) if mirror is not None else None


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


async def _claim_run(job: QuestionJob) -> Claim:
    """Claim the job's run in the ledger; a claim older than the visibility window counts as dead.

    (new job) -> Claim("claimed") ; (same job again while running) -> Claim("running")
    """
    async with async_session() as db:
        claim = await claims.try_claim(
            db, request_id=job.job_id, customer_code=job.customer_code, channel="teams",
            now=datetime.now(timezone.utc),
            stale_after=timedelta(seconds=settings.teams_sqs_visibility_seconds))
        await db.commit()
        return claim


async def _finish_run(job: QuestionJob, payload: AnswerPayload) -> None:
    async with async_session() as db:
        await claims.finish(db, request_id=job.job_id, result=payload.model_dump(mode="json"),
                            now=datetime.now(timezone.utc))
        await db.commit()


async def _resolve_customer(tenant_id: str) -> str | None:
    """The active customer this Teams tenant is bound to in Postgres, or None.

    (bound, enabled, customer active) -> "acme" ; (unbound | disabled | customer inactive) -> None
    """
    async with async_session() as db:
        binding = await TeamsBindingRepository(db).get_by_tenant(tenant_id)
        if binding is None or not binding.enabled:
            return None
        if not await CustomerRepository(db).exists(binding.customer_code, must_be_active=True):
            return None
        return binding.customer_code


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


async def _check_access(job: QuestionJob) -> str | None:
    """Whether the person may ask, at the site in view: None to run, else the refusal sentence.

    (u-7 supervisor of BRI asks about BRI) -> None ; (about LON) -> "…outside your sites…" ;
    (no user row) -> "You have no access yet…"
    """
    now = history.utc_now()
    async with async_session() as db:
        record = await access.access_record_for(db, job.customer_code, job.sender_object_id)
        decision = access.decide(record, "ask", job.site_id)
        if decision.is_allowed:
            await access.touch_last_active(db, job.customer_code, job.sender_object_id, now=now,
                                           tenant_id=job.tenant_id)
            await db.commit()
            return None
        # a refusal that changes nothing is still audited: it is the trail the Admin reads
        await access.record_audit_event(
            db, job.customer_code, actor_object_id=job.sender_object_id, actor_name=job.sender_name,
            action="ask.refused", capability_code="ask", decision="refused", site_id=job.site_id,
            request_id=job.job_id, text=f"{job.sender_name or job.sender_object_id} was refused: "
                                        f"{decision.reason}", at=now)
        await db.commit()
    if record is None:
        return NO_ACCESS_YET
    if decision.outcome == "needs_approval":
        return ASK_NEEDS_APPROVAL
    return f"You cannot ask that here: {decision.reason}. Ask your admin if that is wrong."


NO_ACCESS_YET = ("You have no access to eSmart Eye yet. Ask your admin to add you; nothing was "
                 "looked up.")
ASK_NEEDS_APPROVAL = ("Asking the assistant needs approval for your role. A request has not been "
                      "sent automatically; ask your admin or Ops manager.")


async def _access_loop(stop: asyncio.Event) -> None:
    """Rewrite the access rows for the edge every minute, expire old approvals, purge old audit."""
    mirror = _mirror_writer()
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
            while await _TRACES.purge_once(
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
    mirror = _mirror_writer()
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
    mirror = _mirror_writer()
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
    mirror = _mirror_writer()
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


async def _run_task_query(task, site_ids=None) -> dict:
    """A task's attached question answered as its owner (step 10): the same gateway as a Teams
    question, the owner's record deciding, no conversation memory.

    (schedule "short products list" by u-7) -> {"answer", "blocks", ...}
    """
    job = QuestionJob(job_id=f"task-{task.id}-{int(datetime.now(timezone.utc).timestamp())}",
                      tenant_id="", customer_code=task.customer_code,
                      conversation_id=f"task:{task.id}", sender_object_id=task.owner_object_id,
                      sender_name=task.owner_name, question=task.query_text or task.title, source="tab",
                      site_id=task.site_id)
    refusal = await _check_access(job)
    if refusal:
        return {"answer": refusal, "blocks": []}
    # A routine sent to a group's channels reads inside that group's sites (program step 3);
    # one sent to its owner reads as its owner does.
    within = None
    if getattr(task, "target", None) == "channel" and getattr(task, "target_group_id", None):
        async with async_session() as db:
            within = await groups_store.sites_of(db, task.customer_code, task.target_group_id)
    # and always inside the sites the routine was saved for (chunk 296): a site its owner was
    # given since is not read, whatever the owner may see today
    within = routine_scope.within_for(task, within)
    # the run's own frozen sites (chunk 297) narrow it once more: a run started from the
    # Brighton view reads Brighton, whatever is selected by the time the model answers
    if site_ids is not None:
        frozen = set(site_ids) if within is None or within.all_sites else set(site_ids) & set(within.site_ids)
        within = groups_store.GroupSites.of(False, sorted(frozen))
    # the run's trace id rides with the answer, so the routine's run row can name it (chunk 221)
    answer, trace_id = await _run_agent_traced(job, [], within=within)
    return {**answer, "trace_id": trace_id}


async def _tasks_loop(stop: asyncio.Event) -> None:
    """The reminders and schedules (step 10): every tick fires what is due, checks the condition
    schedules, and rewrites the task rows of the people touched; once a minute every task row."""
    mirror = _mirror_writer()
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
            fired = await tasks_runner.tick(mirror, run_query=_run_task_query, enqueue=notifications.enqueue,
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
    mirror = _mirror_writer()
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
        sqs=sqs, queue_url=queue_url, poster=poster, run_agent=_run_agent, load_history=_load_history,
        record_exchange=_record_exchange, resolve_customer=_resolve_customer,
        concurrency=settings.teams_consumer_concurrency,
        visibility_seconds=settings.teams_sqs_visibility_seconds, wait_seconds=settings.teams_sqs_wait_seconds,
        run_command=functools.partial(run_command, run_query=_run_task_query),
        run_timeout_seconds=settings.analytics_agent_run_timeout_seconds,
        claim_run=_claim_run, finish_run=_finish_run, read_freshness=_read_freshness, test_view_of=_test_view_of,
        progress_factory=_progress_factory, check_access=_check_access)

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
