"""How one Teams question is answered: the handler, then the steps it calls, in call order.

`TeamsQuestionConsumer` (app/services/teams/consumer.py) owns the queue: receive, claim, post,
delete. For the answer it makes one call, `TeamsQuestionHandler.answer(job)`, the first class
below. The handler decides in order: is the tenant bound to this customer, is the job a command,
may the person ask here, and only then the earlier turns, the agent run and the stored exchange.
Each of those steps is a function further down, called directly. `app/teams_consumer.py` (the
process entrypoint) only builds the handler. A routine's saved question (`run_task_query`) uses
the same step functions without the queue.

It sits beside the entrypoint, not under app/services, because it imports the agent package and
only a channel may (tests/test_agent_layout_chunk153.py).
"""

import asyncio
import logging
import re
from contextvars import ContextVar
from datetime import datetime, timezone
from decimal import Decimal

from app.agent.capabilities.registry import ToolRegistry
from app.agent.contracts import AgentRequest, ConversationType, Principal
from app.agent.gateway import count_fixed_reply, replies, run_request
from app.agent.gateway.choices import RESUME_COMMAND
from app.agent.gateway.shadow import ShadowClassifier
from app.agent.profiles import load_profile
from app.agent.router.router import ModelRouter
from app.agent.runtime.grounded import GroundedAgent
from app.config.database import async_session
from app.persistence.repositories.customer_repository import CustomerRepository
from app.persistence.repositories.site_repository import SiteRepository
from app.persistence.repositories.teams_repository import TeamsBindingRepository, TeamsConversationRepository
from app.services import access, scoped_data
from app.services.agent_quotas.admission import PostgresAdmission, QuotaLimits
from app.services.agent_traces.store import PostgresTraceStore
from app.services.agent_choices.store import PostgresChoiceStore
from app.services.agent_subjects.store import PostgresSubjectStore
from app.services.agent_usage.events import PostgresUsageLog
from app.services.agent_usage.store import PostgresUsageStore
from app.services.analytics_agent.namespaces import (actions_namespace, analytics_namespace, logs_namespace,
                                                     presentation_namespace)
from app.services.groups import store as groups_store
from app.services.logspace_agent.namespaces import logspace_namespace
from app.services.tasks import scope as routine_scope
from app.services.teams import history, scope_label, titles
from app.services.teams.commands import run_command
from app.services.teams.consumer import (CUSTOMER_MISMATCH, CUSTOMER_NOT_READY, MODEL_UNAVAILABLE,
                                         JobAnswer, cited_transaction_ids, failure_message)
from app.services.teams.contracts import AnswerPayload, QuestionJob
from app.services.teams.freshness import freshness_for
from app.services.teams.memory import ConversationMemory
from app.services.teams.mirror import build_mirror_writer_from_settings
from app.services.teams.progress import ProgressReporter
from app.services.test_mode import store as test_store
from app.services.watchlist import ask_hooks
from app.settings import settings

logger = logging.getLogger(__name__)

# This process's registry: every namespace, so the profile's list and the clash rule mean the
# same here as in the API; the runners open their own sessions on the app pool.
REGISTRY = ToolRegistry([logs_namespace(), analytics_namespace(), logspace_namespace(),
                          presentation_namespace(settings.analytics_agent_presentation),
                          actions_namespace(settings.analytics_agent_presentation)])
# Where the gateway stores each run's redacted trace (agent_traces), in its own short session.
TRACES = PostgresTraceStore(async_session)
# Admission before any model call: shared counters every consumer and web process changes.
ADMISSION = PostgresAdmission(async_session, QuotaLimits.from_settings())
# One router per process: it holds the providers' breakers and bulkheads for every run here.
ROUTER = ModelRouter()
# Where every run's model calls are summed per tenant and day (usage_daily).
USAGE = PostgresUsageStore(async_session)
# Where every run leaves its usage record (agent_usage_events): who, what, outcome, cost.
USAGE_LOG = PostgresUsageLog(async_session)
# In shadow mode it scores each question beside the answer and only records (chunk 373).
CLASSIFIER = ShadowClassifier(ROUTER)
# What each turn of a conversation was about, as fields (agent_focus_subjects, chunk 381).
SUBJECTS = PostgresSubjectStore(async_session)
# The open clarification cards (agent_pending_choices, chunk 386); a press claims one once.
CHOICES = PostgresChoiceStore(async_session)
# The claimed card the current answer continues. It is set only by `_resume_choice`, after
# the store accepted the claim, so a job can never declare itself resumed.
_RESUMED: ContextVar[dict | None] = ContextVar("resumed_choice", default=None)


def resumed_choice() -> dict | None:
    """The claimed clarification card this answer continues, or None for a new message."""
    return _RESUMED.get()


def is_clarification_reply(job: QuestionJob) -> bool:
    """Whether the message is the typed answer to a question the assistant asked, so that a
    reply that is still unclear is not answered with a second card.

    (context {"choice": {...}}) -> True ; (no context, or an advisory's) -> False
    """
    return "choice" in (job.context or {})


class TeamsQuestionHandler:
    """Decides the answer to one Teams job; `answer` is the one call the queue worker makes.

    Example, Sam (u-7), a supervisor of BRI at the customer "acme", asks on the site BRI:
        answer(job)
          _customer_problem   tenant "teams-123" is bound to "acme", as the job says -> go on
          (not a command)
          _access_refusal     u-7 may ask on BRI -> go on, before any model has run
          _answer_question    earlier turns, the agent run, the freshness stamp, the stored turn
        -> JobAnswer(AnswerPayload(status="ok", answer="Two items were short ..."))

    Each step is a function of this file, called directly: read `answer` top to bottom and
    jump into the function a step names. The class holds no state.
    """

    async def answer(self, job: QuestionJob) -> JobAnswer:
        """The answer to post for one job; whatever goes wrong becomes a sentence, never a crash.

        (a question) -> JobAnswer(ok payload) ; (a command) -> JobAnswer(its confirmation, its
        follow-ups) ; (wrong tenant | no access | agent failed) -> JobAnswer(error payload
        holding the sentence to show)
        """
        base = dict(job_id=job.job_id, conversation_id=job.conversation_id)
        try:
            # Step 1: Check the customer against the tenant binding in Postgres, not the job,
            # because the edge's copy can be stale and a forged job could name any log space.
            problem = await self._customer_problem(job)
            if problem is not None:
                return JobAnswer(AnswerPayload(**base, status="error", answer=problem))
            # Step 2: Run a command at once, because it is an action, not a question: the agent
            # never runs for it and nothing is recorded as a turn.
            # A button of a clarification card is the one command that is a question: it
            # continues the card's own question, so it goes through the access check and the
            # agent like any question.
            if job.command is not None and job.command.kind == RESUME_COMMAND:
                return await self._resume_choice(job, base)
            if job.command is not None:
                return await self._answer_command(job, base)
            # Step 3: Refuse before any model runs when the person may not ask here, so that a
            # refusal costs nothing and the refusal sentence is the whole answer.
            refusal = await self._access_refusal(job)
            if refusal is not None:
                return JobAnswer(AnswerPayload(**base, status="error", answer=refusal))
            # Step 4: Only now ask the agent, with the earlier turns the person may read.
            return JobAnswer(await self._answer_question(job, base))
        except Exception as exc:
            message = failure_message(exc)
            log = logger.critical if message == MODEL_UNAVAILABLE else logger.exception
            log("Teams job %s: agent failed for %s: %s", job.job_id, job.customer_code, exc,
                exc_info=message != MODEL_UNAVAILABLE)
            return JobAnswer(AnswerPayload(**base, status="error", answer=message))

    async def _customer_problem(self, job: QuestionJob) -> str | None:
        """Why the job's customer cannot be trusted, as the sentence to show, or None when it can.

        (tenant bound to acme, job names acme) -> None ; (tenant unbound) -> CUSTOMER_NOT_READY ;
        (tenant bound to acme, job names other) -> CUSTOMER_MISMATCH
        """
        bound = await resolve_customer(job.tenant_id)
        if bound is None:
            logger.warning("Teams job %s: tenant %s unbound, disabled or its customer inactive",
                           job.job_id, job.tenant_id)
            return CUSTOMER_NOT_READY
        if bound != job.customer_code:
            logger.warning("Teams job %s refused: tenant %s is bound to %s, the job names %s",
                           job.job_id, job.tenant_id, bound, job.customer_code)
            return CUSTOMER_MISMATCH
        return None

    async def _resume_choice(self, job: QuestionJob, base: dict) -> JobAnswer:
        """The answer to the question of a clarification card, continued with the subject the
        person pressed; a card that may not be used does nothing.

        (Sam presses "route 14" on his own open card) -> the answer for route 14 ;
        (a second press, another person's card, another site, an expired card) -> "That choice
        is no longer available" and nothing runs ; (Sam may no longer ask here) -> the refusal
        """
        # Step 1: Check access before the card is touched, so that a person who may no longer
        # ask here cannot continue an old question, and their card is not used up either.
        refusal = await self._access_refusal(job)
        if refusal is not None:
            return JobAnswer(AnswerPayload(**base, status="error", answer=refusal))
        payload = job.command.payload
        choice_id, subject_id = payload.get("choice_id"), payload.get("subject_id")
        claimed = None
        if isinstance(choice_id, str) and isinstance(subject_id, str):
            # Step 2: Claim the card once, in the view the person has now: the store matches
            # the card's person, conversation, site, company and data space, and its expiry.
            _, scope = await asker(job)
            claimed = await CHOICES.claim(
                choice_id, subject_id, tenant=job.customer_code,
                conversation_id=job.conversation_id, user_id=job.sender_object_id,
                site_id=job.site_id, data_scope=scope, now=datetime.now(timezone.utc))
        if claimed is None:
            return JobAnswer(AnswerPayload(**base, status="ok", answer=replies.CHOICE_GONE,
                                           answered_at=datetime.now(timezone.utc)))
        # Step 3: Answer the card's own question as a question. Only this claimed card marks
        # the run as resumed; nothing a job says about itself can.
        question = job.model_copy(update={"question": claimed["question"], "command": None,
                                          "context": None})
        mark = _RESUMED.set({"subject_id": claimed["subject_id"], "decision": claimed["decision"]})
        try:
            return JobAnswer(await self._answer_question(question, base))
        finally:
            _RESUMED.reset(mark)

    async def _answer_command(self, job: QuestionJob, base: dict) -> JobAnswer:
        """The confirmation of a command, with the follow-up work to start once it is posted.

        (add a watch) -> ok payload "Watching ..." ;
        (a refused command) -> error payload "Could not record that: ..." ;
        (a command that ran, but whose reply cannot be built) -> the error payload, and still
        the follow-ups the command handed back
        """
        # Step 1: Keep the follow-ups outside the try, so that work a command asked for is not
        # lost when the reply itself fails afterwards (a block the answer contract refuses).
        follow_ups: tuple = ()
        try:
            outcome = await run_command(job, run_query=run_task_query)
            # an access command answers with a line and a receipt, any other with a line only
            text = outcome if isinstance(outcome, str) else outcome.text
            blocks = [] if isinstance(outcome, str) else list(outcome.blocks)
            follow_ups = () if isinstance(outcome, str) else tuple(outcome.after_answer)
            # Step 2: Build the reply last, because it is the one line here that can fail after
            # the command has already done its work.
            payload = AnswerPayload(**base, status="ok", answer=text, blocks=blocks,
                                    answered_at=datetime.now(timezone.utc))
            return JobAnswer(payload, after_answer=follow_ups)
        except Exception as exc:  # noqa: BLE001 - a refused command is a sentence, never a crash
            logger.warning("Teams job %s: command %s refused: %s", job.job_id, job.command.kind, exc)
            return JobAnswer(AnswerPayload(**base, status="error",
                                           answer=f"Could not record that: {exc}"),
                             after_answer=follow_ups)

    async def _access_refusal(self, job: QuestionJob) -> str | None:
        """The sentence that refuses the person, or None when they may ask at the site in view.

        (supervisor of BRI asks on BRI) -> None ; (no user row) -> "You have no access ... yet"
        """
        refusal = await check_access(job)
        if refusal is not None:
            logger.info("Teams job %s refused by access control for %s", job.job_id, job.sender_object_id)
        return refusal

    async def _delivery_refusal(self, job: QuestionJob, built: dict | None) -> str | None:
        """Why a prepared answer may not be sent to this person now, or None when it may.

        The draft checks said the answer is backed by tool results; this says whether it may
        reach the person at all (safeguard `answer_access`, app/agent/safeguards.py): their Ask
        permission at the view, then the company and every site the answer was built within
        (`built`, from `built_for`), compared with what they may read now.
        (Priya still holds Brighton and London) -> None ; (London was taken from her while the
        answer was prepared) -> "Your access to London changed ..." ; (no data behind the
        answer, built None) -> the Ask check alone
        """
        # Step 1: Ask permission at the view, as on arrival, because a person switched off or
        # moved away from the selected site may not receive anything here.
        refusal = await self._access_refusal(job)
        if refusal is not None or built is None:
            return refusal
        # Step 2: Compare the answer's data scope with the scope the person has now, because
        # Ask may still work while one site the answer read was taken away.
        _, now = await asker(job)
        async with async_session() as db:
            names = await scope_label.site_names(db, job.customer_code)
        lost = scope_lost(built, now, names)
        if lost is None:
            return None
        logger.info("Teams job %s: the answer's data scope is no longer the asker's: %s",
                    job.job_id, lost)
        return (f"Your access changed while this answer was prepared ({lost}), so it was not "
                "sent. Ask again to get an answer for what you may see now.")

    async def _answer_question(self, job: QuestionJob, base: dict) -> AnswerPayload:
        """The agent's answer to a question, stamped and recorded as the person will see it.

        (question on live data) -> ok payload ; (asker in Test) -> ok payload with `test_label`
        """
        # Step 1: Read the earlier turns of the mode the person is in, because a person in Test
        # reads the test space: their history holds only test turns and a live question's only
        # live ones, so the agent never quotes one in the other. The loader takes the job, so
        # the turns also follow the site the question reads.
        test = await view_of_test_data(job)
        if test is None:
            history = await load_history(job)
        else:
            history = await load_history(job, test_label=test[1])
        # Step 2: Run the agent and report progress while it runs, so that the page can show
        # what is happening; the reporter is closed even when the run fails.
        progress = progress_factory(job)
        if progress is not None:
            await progress.started()
        try:
            result = await run_agent(job, history, progress)
        finally:
            if progress is not None:
                await progress.finished()
        # Step 3: Ask the delivery question, apart from whether the draft is right: preparing
        # an answer takes seconds and the person's access may have been removed meanwhile.
        # Nothing of a refused answer is sent or kept.
        refusal = await self._delivery_refusal(job, result.get("built_for"))
        if refusal is not None:
            logger.info("Teams job %s: access was removed while the answer was prepared", job.job_id)
            return AnswerPayload(**base, status="error", answer=refusal)
        answer = (result.get("answer") or "").strip() or "I could not find anything to say about that."
        # Step 4: Stamp the answer with its times and the figures' freshness, so that the page
        # can say when it was asked, answered, and how settled the numbers are.
        space = test[0] if test is not None else job.customer_code
        fresh = await read_freshness(space)
        payload = AnswerPayload(**base, status="ok", answer=answer,
                                cited_transaction_ids=cited_transaction_ids(result),
                                tool_call_count=len(result.get("tool_calls") or []),
                                evidence=result.get("evidence_data") or None,
                                blocks=list(result.get("blocks") or []),
                                asked_at=job.enqueued_at, answered_at=datetime.now(timezone.utc),
                                data_as_of=fresh.get("data_as_of"),
                                provisional=bool(fresh.get("provisional", False)),
                                test_label=test[1] if test is not None else None)
        # Step 5: Record the exchange as posted, so that the agent's memory and the history
        # hold the same answer the person saw.
        await record_exchange(job, payload)
        return payload


def conversation_type(source: str) -> ConversationType:
    """The kind of conversation a job came from; both doors are one person today.

    >>> conversation_type("tab"), conversation_type("bot")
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


def is_question(job: QuestionJob) -> bool:
    """Whether a job is a person's own question, not a routine's run (step 90: only a question
    follows the asker into test data; a routine of theirs keeps running on live data).

    >>> is_question(QuestionJob(job_id="j1", tenant_id="t", customer_code="c", conversation_id="c",
    ...                          sender_object_id="u", question="q", source="tab"))
    True
    """
    return trigger_of(job) == "ask"


async def view_of_test_data(job: QuestionJob) -> tuple[str, str] | None:
    """(test space, label) when the asker of a question looks at test data, else None (step 90).

    (Admin in Test on acme-test 940, a question) -> ("acme-test", "Test · 940") ; (a routine run) -> None
    """
    if not is_question(job) or job.command is not None:
        return None
    async with async_session() as db:
        record = await access.access_record_for(db, job.customer_code, job.sender_object_id)
        if not test_store.may_switch(record):
            return None
        view = await test_store.view_for(db, job.customer_code, job.sender_object_id)
    return (view.space, view.label) if view else None


async def asker(job: QuestionJob, within=None) -> tuple[access.AccessRecord | None, scoped_data.DataScope]:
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
        test = await test_store.scope_for(db, record, job.customer_code) if is_question(job) else None
        base = test if test is not None else await scoped_data.scope_for(db, record,
                                                                         customer_code=job.customer_code)
        # Step 2: Cut it down by every rule that applies to this run, in order, so that a new
        # limit is one more rule in `narrowings` instead of another branch here
        scope = await scoped_data.apply_narrowings(db, base, narrowings(job, within, is_test=test is not None))
    return record, scope


def built_for(scope: scoped_data.DataScope) -> dict:
    """The company and sites an answer was built within, kept with it for the delivery check.

    (DataScope(company "701", sites BRI and LON)) -> {"company": "701", "all_sites": False,
    "site_ids": ["BRI", "LON"]}
    """
    return {"company": scope.company, "all_sites": scope.all_sites, "site_ids": list(scope.site_ids)}


def scope_lost(built: dict, now: scoped_data.DataScope,
               names: dict[str, str] | None = None) -> str | None:
    """What of an answer's data scope the person no longer holds, in words, or None.

    >>> now = scoped_data.DataScope(customer_code="c", company="701", site_ids=("BRI",))
    >>> scope_lost({"company": "701", "all_sites": False, "site_ids": ["BRI", "LON"]}, now)
    'access to site LON'
    >>> scope_lost({"company": "701", "all_sites": False, "site_ids": ["BRI"]}, now) is None
    True
    """
    if now.closed_reason:
        return now.closed_reason
    if built.get("company") is not None and built["company"] != now.company:
        return f"company {built['company']} is not the company in use now"
    if now.all_sites:
        return None
    if built.get("all_sites"):
        return "access to every site"
    lost = [site for site in built.get("site_ids") or () if site not in now.site_ids]
    shown = ", ".join((names or {}).get(site, site) for site in lost)
    return f"access to site {shown}" if lost else None


def narrowings(job: QuestionJob, within, *, is_test: bool) -> tuple[scoped_data.ScopeNarrowing, ...]:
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
    if is_question(job):
        reason = test_store.SITE_NOT_IN_COMPANY if is_test else scoped_data.OUTSIDE_YOUR_SITES
        rules.append(scoped_data.SelectedSiteNarrowing(job.site_id, outside_reason=reason))
    return tuple(rules)


async def data_scope_of(job: QuestionJob) -> scoped_data.DataScope:
    """The data the asker may read: (u-7, supervisor of BRI) -> DataScope(sites=("BRI",))."""
    return (await asker(job))[1]


def access_facts(record: access.AccessRecord | None, scope: scoped_data.DataScope,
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


def allowed_permissions(record: access.AccessRecord | None) -> frozenset[str] | None:
    """What the asker may do right now, for the tools a model is shown (chunk 384): the
    capabilities their record allows outright. None when there is no record to read them from,
    which cuts nothing: each tool then decides for itself, as it always has.

    (a supervisor who may ask and approve) -> frozenset({"ask", "approve", ...}) ; (no record) -> None
    """
    if record is None:
        return None
    return frozenset(
        capability for capability in record.capabilities
        if access.decide(record, capability).is_allowed
    )


def trigger_of(job: QuestionJob) -> str:
    """What started the run, for the trace: a routine's job id says so, anything else is a question.

    (job "task-7-1764072000") -> "routine" ; (job "j1") -> "ask"
    """
    return "routine" if job.job_id.startswith("task-") else "ask"


async def run_agent(job: QuestionJob, history: list[dict], progress=None) -> dict:
    """One Teams question answered under a context built from the job; the legacy result dict.

    (job for acme by u-7, earlier turns) -> {"answer", "stop_reason", "tool_calls", ...}
    """
    return (await run_agent_traced(job, history, progress))[0]


async def run_agent_traced(job: QuestionJob, history: list[dict],
                            progress=None, within=None) -> tuple[dict, str | None]:
    """The answer as `run_agent` gives it, with the trace id of the run that produced it.

    (a question the model answered) -> ({"answer": ...}, "9f3c...") ;
    (one answered before the model, as "what can I ask") -> ({"answer": ...}, None)
    """
    # Step 0: Two kinds of message never need the model (step 18): "what can I ask" is answered from
    # the catalogue for the asker's record, and a slash command is turned into the words the model
    # reads, or answered with the commands the asker may use
    text, direct = await before_the_model(job, within)
    if direct is not None:
        # A request answered by a rule is still one request: it is counted once in the usage
        # log, with no model call behind it (chunk 390).
        await count_direct_answer(job)
        return direct, None
    # Step 1: Build the request from the job, so that who asked and where is fixed before any
    # model runs; the gateway builds the context and the runtime never reads settings.
    # The asker's sites become the limit every data tool reads within (step 45), and the model is
    # told of a limit so that it names it instead of answering "no data" for another site.
    record, data_scope = await asker(job, within)
    # A person in Test reads and writes a separate part of the conversation memory, for the
    # same reason their history holds only test turns: a test subject is never offered in Live.
    test = await view_of_test_data(job)
    from app.services.ask import slash  # imported here as in before_the_model
    request = AgentRequest(
        request_id=job.job_id, tenant=job.customer_code,
        principal=Principal(tenant=job.customer_code, object_id=job.sender_object_id,
                            display_name=job.sender_name,
                            roles=(record.role_code,) if record is not None else ()),
        profile="analytics", text="\n\n".join(part for part in (text, data_scope.note) if part),
        conversation_id=job.conversation_id,
        conversation_type=conversation_type(job.source), site_id=job.site_id,
        data_scope=data_scope, access=access_facts(record, data_scope, job),
        trigger=trigger_of(job),
        memory_partition=f"test:{test[1]}" if test is not None else "",
        asked_text=job.question,
        allowed_permissions=allowed_permissions(record),
        # The rule layer names the tool of an action command this person may use; with
        # routing on, the run is then an action and is shown that tool only.
        command_tool=slash.command_tool(record, job.question),
        resumed_choice=resumed_choice(), is_clarification_reply=is_clarification_reply(job),
        glossary=await business_glossary(data_scope))
    # Step 2: Name the profile; it lists its namespaces, and the registry binds their tools.
    runtime = GroundedAgent(job.customer_code, profile=load_profile("analytics"),
                            registry=REGISTRY, router=ROUTER)
    result = await run_request(request, runtime=runtime, prior_turns=tuple(history),
                               trace_store=TRACES, admission=ADMISSION, usage_store=USAGE,
                               usage_log=USAGE_LOG, classifier=CLASSIFIER,
                               subject_store=SUBJECTS, choice_store=CHOICES,
                               on_event=progress.on_event if progress is not None else None)
    # Step 3: Mark the answer's entities as watched or not and add the one suggestion the
    # watchlist's rules allow (step 14c); a failure here never costs the answer
    # Step 4: Keep the company and sites the answer was built within, so that the delivery
    # check compares them with the person's access when the answer is about to be sent.
    answered = await ask_hooks.decorate_safely(result.to_legacy_dict(), job)
    return {**answered, "built_for": built_for(data_scope)}, result.trace_id or None


def direct_answer(text: str, blocks: list[dict]) -> dict:
    """A result dict the consumer treats like the agent's, for an answer that needed no model.

    >>> sorted(direct_answer("Pick a topic", [{"type": "topics", "topics": []}]))[:3]
    ['answer', 'blocks', 'evidence']
    """
    return {"answer": text, "stop_reason": "end_turn", "tool_calls": [], "iterations": 0, "retries": 0,
            "model": "catalogue", "evidence": None, "evidence_data": None, "withheld_figures": [], "blocks": blocks}


async def before_the_model(job: QuestionJob, within=None) -> tuple[str, dict | None]:
    """The words the model reads, or a direct answer: the catalogue for "what can I ask", the
    commands for a slash the asker may not use, the framed words for a slash they may. `within`
    (a group's sites) keeps a report command inside the channel it is posted to (chunk 285).

    ("What can I ask you about?") -> ("…", the topics answer) ; ("/graph fill rate") -> ("Show fill rate as a chart", None) ;
    ("How many deliveries?") -> (the framed question, None)
    """
    from app.services.ask import catalogue, slash

    question = job.question or ""
    if not (slash.parse(question) or catalogue.is_capability_question(question)):
        # With routing on, a question that names another site than the selected one is
        # answered here, before any model runs: the site is never taken from the wording.
        mismatch = await site_mismatch_answer(job)
        if mismatch is not None:
            return question, mismatch
        return framed_question(job), None
    async with async_session() as db:
        record = await access.access_record_for(db, job.customer_code, job.sender_object_id)
    if catalogue.is_capability_question(question):
        text, block = catalogue.capability_answer(record)
        return question, direct_answer(text, [block])
    resolved = slash.resolve(question, record)
    if resolved is not None and resolved.report_command is not None:
        # step 39: /brief and /review are the routine library's reports, answered without the model
        from app.services.ask import briefs
        # The report reads inside the asker's own scope (chunk 279), as every Ask tool does, so
        # it holds one company's rows and none that name no company; a routine sent to a
        # group's channel reads inside the group's sites as well (chunk 285)
        _, scope = await asker(job, within)
        if scope.is_closed:
            return question, direct_answer(f"No figures to report: {scope.closed_reason}.", [])
        # the consumer's own database user, as before this chunk; only the scope is added
        async with scoped_data.open_session(async_session, scope) as db:
            text, blocks = await briefs.answer(db, resolved.report_command, job.customer_code, job.site_id,
                                               record, scope=scope)
        return question, direct_answer(text, blocks)
    if resolved is not None and resolved.answer is not None:
        return question, direct_answer(resolved.answer, [])
    return resolved.text if resolved is not None else framed_question(job), None


async def count_direct_answer(job: QuestionJob) -> None:
    """One usage record for a question answered before any model: who asked, their role, the
    site in view, the outcome "fixed_reply". No text is recorded.

    (Sam's "what can I ask you about?") -> one record for Sam, supervisor, BRI, fixed_reply
    """
    async with async_session() as db:
        record = await access.access_record_for(db, job.customer_code, job.sender_object_id)
    role = record.role_code if record is not None else None
    request = AgentRequest(
        request_id=job.job_id, tenant=job.customer_code,
        principal=Principal(tenant=job.customer_code, object_id=job.sender_object_id,
                            display_name=job.sender_name, roles=(role,) if role else ()),
        # the usage record keeps no text; the request only needs some, so the job's own is used
        profile="analytics", text=job.question or "-", conversation_id=job.conversation_id,
        site_id=job.site_id,
        access={"role": role} if role else None, trigger=trigger_of(job))
    await count_fixed_reply(request, usage_log=USAGE_LOG)


async def business_glossary(data_scope) -> dict:
    """The words of the published metrics this person's site can be served; nothing when the
    dictionary cannot be read, and nothing for All sites, which the metrics tool does not serve.

    (BRI selected, fill_rate mapped) -> {"metrics": ("Fill rate", ...)} ; (a read error) -> {}
    """
    from app.services.business_dictionary import metrics as dictionary

    site = getattr(data_scope, "selected_site", None) or (
        data_scope.site_ids[0] if data_scope is not None and not data_scope.all_sites
        and len(data_scope.site_ids) == 1 else None)
    if site is None:
        return {}
    try:
        return await dictionary.glossary(customer_code=data_scope.customer_code, sites=(site,))
    except Exception:  # noqa: BLE001 - a missing glossary must never stop a question
        logger.exception("ask.glossary_unavailable")
        return {}


async def site_mismatch_answer(job: QuestionJob) -> dict | None:
    """The fixed reply for a question about another site than the selected one, or None.

    (Brighton selected, "how many shorts in London?", the asker holds London) -> the direct
    answer "You have Brighton selected. Switch to London or All sites ..." ;
    (routing off, All sites selected, the same site, or a site the asker does not hold) -> None
    """
    from app.services.ask import site_mismatch

    # Step 1: Only with routing on and one site selected, so that nothing changes for a server
    # where routing is off, and "All sites" keeps meaning every site the person holds.
    is_routing_on = settings.agent_classifier_mode.strip().lower() == "on"
    selected = job.site_id
    if not is_routing_on or not selected or selected == access.ALL_SITES:
        return None
    async with async_session() as db:
        record = await access.access_record_for(db, job.customer_code, job.sender_object_id)
        sites = await SiteRepository(db).list_active(job.customer_code)
    # Step 2: A held site can be switched to. A site the person does not hold gets a fixed
    # refusal before any read: run in the selected site's scope, its figures could pass for the
    # other site's (Codex's review of Gate 2 step M; plan C4: no figures).
    names = {site.site_id: site.name for site in sites}
    other = site_mismatch.other_site_named(job.question or "", selected=selected,
                                           sites=list(names.items()))
    if other is None:
        return None
    is_held = record is not None and record.may_see(other[0])
    if not is_held:
        return direct_answer(site_mismatch.not_held_reply(other), [])
    return direct_answer(
        site_mismatch.mismatch_reply((selected, names.get(selected, selected)), other), [])


async def load_history(job: QuestionJob, *, test_label: str | None = None) -> list[dict]:
    """The earlier turns of the job's conversation the model may read: its mode's (step 90), and
    within the same narrowed scope the question reads its data in (chunk 319).

    (LON turn, then a question on BRI) -> the BRI turns only ; (All sites) -> visible sites' and
    All sites turns ; (Supervisor of BRI on LON, a closed scope) -> []
    """
    # Step 1: Build the scope exactly as the run does, so the history follows the selected site
    # and the person's access as they are now, never as they were when a turn was asked
    _, scope = await asker(job)
    # Step 2: Read only the turns that scope covers
    async with async_session() as db:
        return await ConversationMemory(db, max_turns=settings.teams_history_turns).history(
            job.conversation_id, job.customer_code, test_label=test_label,
            sites=scoped_data.history_within(scope))


async def read_freshness(customer_code: str) -> dict:
    """When the customer's figures are from and whether they are still moving, for the answer's stamp.

    ("tmp-live" with unsealed share 0.3) -> {"data_as_of": <watermark>, "provisional": True}
    """
    async with async_session() as db:
        fresh = await freshness_for(db, customer_code, threshold=Decimal(str(settings.teams_provisional_share)))
    return {"data_as_of": fresh.data_as_of, "provisional": fresh.provisional}


async def record_exchange(job: QuestionJob, payload: AnswerPayload) -> None:
    """Store the exchange for the agent's memory and the history, then mirror the history rows.

    (job j1 by u-7, payload) -> two turn rows ; USER#u-7#HISTORY and USER#u-7#TURN#j1 rewritten
    """
    now = history.utc_now()
    async with async_session() as db:
        await ConversationMemory(db, max_turns=settings.teams_history_turns).record(
            job.conversation_id, job.customer_code, question=job.question, answer=payload.answer,
            job_id=job.job_id, details=history.details_from(job, payload))
        # the thread's header: created on the first question, bumped on every later one (step 6b)
        header = await TeamsConversationRepository(db).touch_conversation(
            job.customer_code, job.conversation_id, sender_object_id=job.sender_object_id,
            title=job.question, site_id=job.site_id, now=now)
        # chunk 330: a new conversation gets its short title once, in the background, so the
        # answer is never held up by the extra model call
        if header.turn_count == 1 and settings.teams_short_titles:
            start_retitle(job, payload)
        # the mirror is a nicety: a failed write is logged, the answer is already stored and posted
        mirror = mirror_writer()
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


#: chunk 330: the title tasks still running, kept so none is collected before it ends
_TITLE_TASKS: set[asyncio.Task] = set()


def first_sentence(answer: str) -> str:
    """The answer's first sentence without its bold marks, for the title's prompt.

    >>> first_sentence("**8 products were short today.** Mushroom was the biggest gap.")
    '8 products were short today.'
    """
    plain = answer.replace("**", "").strip()
    match = re.match(r"(.+?[.!?])(\s|$)", plain, re.S)
    return (match.group(1) if match else plain.split("\n", 1)[0]).strip()


def title_model_call() -> titles.Invoke:
    """The small model call the short titles use: the topic gate's model when one is set, else the pinned one.

    () -> an async call taking the prompt and giving the model's words ; built on each use, so a
    changed setting is followed without a restart
    """
    from dataclasses import replace

    from langchain_core.messages import HumanMessage

    from app.agent.gateway.context import snapshot_settings
    from app.agent.runtime.grounded import make_model

    model = snapshot_settings().model
    chat = make_model(replace(model, name=model.gate_model or model.name, max_tokens=40, think=False))

    async def invoke(prompt: str) -> str:
        content = (await chat.ainvoke([HumanMessage(content=prompt)])).content
        if isinstance(content, str):
            return content
        return " ".join(str(part.get("text", "")) for part in content if isinstance(part, dict))

    return invoke


def start_retitle(job: QuestionJob, payload: AnswerPayload) -> None:
    """Start the short title of a new conversation in the background; its failure is only logged.

    (first answer of conv-7) -> one task that titles conv-7 and mirrors the history again
    """
    async def mirror_again() -> None:
        mirror = mirror_writer()
        if mirror is None:
            return
        async with async_session() as db:
            await history.mirror_user_history(
                db, mirror, job.customer_code, job.sender_object_id, now=history.utc_now(),
                retention_days=settings.teams_history_retention_days,
                limit=settings.teams_history_entries)

    async def run() -> None:
        try:
            await titles.retitle_conversation(job.customer_code, job.conversation_id, question=job.question,
                                              headline=first_sentence(payload.answer), invoke=title_model_call(),
                                              after=mirror_again)
        except Exception:
            logger.exception("titles.failed conversation=%s", job.conversation_id)

    task = asyncio.create_task(run())
    _TITLE_TASKS.add(task)
    task.add_done_callback(_TITLE_TASKS.discard)


_MIRROR: list = []  # the one mirror writer of this process, built on first use


def mirror_writer():
    """This process's one writer to the edge table, built on first use; None without a table.

    (TEAMS_EDGE_DYNAMODB_TABLE set) -> the same writer on every call ; (not set) -> None
    """
    if not _MIRROR:
        _MIRROR.append(build_mirror_writer_from_settings())
    return _MIRROR[0]


def progress_factory(job: QuestionJob):
    """A reporter writing the job's progress row, or None on an edge with no mirror table.

    (job j1 of acme) -> a reporter writing pk="EYE#acme" sk="JOB#j1#PROGRESS" ; (no table) -> None
    """
    mirror = mirror_writer()
    return ProgressReporter(mirror, job.customer_code, job.job_id) if mirror is not None else None


async def resolve_customer(tenant_id: str) -> str | None:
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


async def check_access(job: QuestionJob) -> str | None:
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


async def run_task_query(task, site_ids=None) -> dict:
    """A task's attached question answered as its owner (step 10): the same gateway as a Teams
    question, the owner's record deciding, no conversation memory.

    (schedule "short products list" by u-7) -> {"answer", "blocks", ...}
    """
    job = QuestionJob(job_id=f"task-{task.id}-{int(datetime.now(timezone.utc).timestamp())}",
                      tenant_id="", customer_code=task.customer_code,
                      conversation_id=f"task:{task.id}", sender_object_id=task.owner_object_id,
                      sender_name=task.owner_name, question=task.query_text or task.title, source="tab",
                      site_id=task.site_id)
    refusal = await check_access(job)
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
    answer, trace_id = await run_agent_traced(job, [], within=within)
    return {**answer, "trace_id": trace_id}
