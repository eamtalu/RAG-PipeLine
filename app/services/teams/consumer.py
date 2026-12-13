"""The Teams question consumer: SQS job in, debugging-agent answer out, posted back to the edge.

Runs as its own process (`python -m app.teams_consumer`), deliberately NOT one of the singleton
worker's loops, so more than one copy can run and SQS will hand each copy different messages.

One message is one question. The lifecycle of a message:

  receive -> parse QuestionJob -> heartbeat starts (keeps extending the SQS visibility timeout)
          -> claim the run -> handler.answer(job) -> store the answer -> post AnswerPayload
          -> delete

This file is delivery only: the queue, the run ledger, the post, the delete. What the answer is
(customer check, command, access, history, agent) is decided by the handler the worker is given;
for Teams that is `TeamsQuestionHandler` in app/teams_question_steps.py.

Every failure inside the agent still produces an answer (status=error, a short human sentence), so
the person in Teams is never left waiting. Only a failure to REACH the edge leaves the message in
the queue: it becomes visible again after the visibility timeout and is retried, and the queue's
redrive policy dead-letters it after a few attempts, which is the alarm.

All boto3 calls run on a worker thread; the event loop is never blocked by its synchronous client.
"""

import asyncio
import logging
import time
from dataclasses import dataclass
from typing import Awaitable, Callable, Protocol

import httpx
from pydantic import ValidationError

from app import log_context
from app.services.agent_runs.claims import Claim
from app.services.model_failures import classify
from app.services.teams.contracts import AnswerPayload, QuestionJob

logger = logging.getLogger(__name__)

ANSWER_FAILED = ("Sorry, I could not answer that one. The question has been logged so the team can "
                 "look at it.")
CUSTOMER_NOT_READY = ("Your organisation's log space is not active on our side yet. "
                      "Please contact your account manager.")
MODEL_UNAVAILABLE = ("The assistant's language model is not available right now (the AI service refused our "
                     "credentials or account). Your question has been logged; the team has been alerted.")
MODEL_BUSY = ("The AI service is busy or unreachable at the moment. Please try again in a minute.")
CUSTOMER_MISMATCH = ("This question was sent to a log space that is not your organisation's, so "
                     "it was not answered. Please try again in a minute; if it keeps happening, "
                     "contact your account manager.")


def failure_message(exc: BaseException) -> str:
    """Turn an agent failure into the sentence the person in Teams sees, by what the provider said.

    (Bedrock AccessDeniedException | anthropic AuthenticationError | a credit refusal)
    -> MODEL_UNAVAILABLE ; (throttling | 5xx | a call timeout | unreachable) -> MODEL_BUSY ;
    (anything else) -> ANSWER_FAILED
    """
    # The one cause worth naming: the model itself is absent, unfunded or refusing us. That is
    # an operator problem, not a data problem, and saying so stops people re-asking.
    if isinstance(exc, RuntimeError) and "anthropic_api_key" in str(exc):
        return MODEL_UNAVAILABLE
    kind = classify(exc)
    if kind in ("auth", "billing"):
        return MODEL_UNAVAILABLE
    if kind in ("throttled", "server_error", "timeout", "unreachable"):
        return MODEL_BUSY
    return ANSWER_FAILED


# ------------------------------------------------------------------------------- ports
class SqsClient(Protocol):
    """The three boto3 SQS calls we use, synchronous, exactly as boto3 spells them."""

    def receive_message(self, **kwargs) -> dict: ...
    def delete_message(self, *, QueueUrl: str, ReceiptHandle: str) -> None: ...
    def change_message_visibility(self, *, QueueUrl: str, ReceiptHandle: str, VisibilityTimeout: int) -> None: ...


class AnswerPoster(Protocol):
    async def post(self, payload: AnswerPayload) -> None:
        """Deliver the answer to the edge. Raise on any failure so the message is retried."""
        ...


class ProgressReporter(Protocol):
    """Where the run's progress goes while a question is answered (step 6)."""

    async def started(self) -> None: ...
    async def finished(self) -> None: ...
    def on_event(self, kind: str, data: dict) -> None: ...


@dataclass(frozen=True)
class JobAnswer:
    """What a handler gives back for one job: the answer to post, and work to start after the post.

    (a question) -> JobAnswer(payload) ; (a command that builds pages afterwards) ->
    JobAnswer(payload, after_answer=(build_the_pages,))
    """

    payload: AnswerPayload
    after_answer: tuple[Callable[[], Awaitable[object]], ...] = ()


class RunLedger(Protocol):
    """Where the worker records each job's run, so that a message delivered twice is answered once.

    Production: `TeamsRunLedger` in app/services/teams/run_ledger.py (Postgres).
    """

    async def claim(self, job: QuestionJob) -> Claim:
        """Claim the job's run before any work.

        (new job) -> Claim("claimed") ; (another consumer has it) -> Claim("running") ;
        (already answered) -> Claim("done", stored=the answer as posted)
        """
        ...

    async def finish(self, job: QuestionJob, payload: AnswerPayload) -> None:
        """Store the answer before it is posted, so that a redelivery replays it.

        (job j1, its payload) -> None, a later claim of j1 is "done" with that payload
        """
        ...


class QuestionHandler(Protocol):
    """Who decides what the answer to a job is; the worker only delivers it.

    Production: `TeamsQuestionHandler` in app/teams_question_steps.py.
    """

    async def answer(self, job: QuestionJob) -> JobAnswer:
        """The answer to post for one job; whatever goes wrong becomes a sentence, never a raise.

        (a question) -> JobAnswer(ok payload) ; (a command) -> JobAnswer(its confirmation, its
        follow-ups) ; (no access | agent failed) -> JobAnswer(error payload with the sentence)
        """
        ...


# ------------------------------------------------------------------------------- HTTP poster
class HttpAnswerPoster:
    """POST the answer to the edge with the shared secret; retry transient failures a few times."""

    def __init__(self, url: str, secret: str, *, timeout_seconds: float = 20.0, attempts: int = 3,
                 backoff_seconds: float = 2.0):
        if not url or not secret:
            raise ValueError("edge answers URL and shared secret are required")
        self._url, self._secret = url, secret
        self._timeout, self._attempts, self._backoff = timeout_seconds, attempts, backoff_seconds

    async def post(self, payload: AnswerPayload) -> None:
        """Deliver one answer to the edge, trying up to three times; raise when it never arrived.

        (edge answers 200) -> None ; (503, 503, 200) -> None after waiting 2 s then 4 s ;
        (404, the edge no longer has the conversation) -> None, the answer is dropped ;
        (401 or another 4xx) -> RuntimeError at once ; (503 three times) -> RuntimeError
        """
        last: Exception | None = None
        async with httpx.AsyncClient(timeout=self._timeout) as client:
            for attempt in range(1, self._attempts + 1):
                try:
                    resp = await client.post(self._url, json=payload.model_dump(mode="json"),
                                             headers={"X-Edge-Secret": self._secret})
                except httpx.HTTPError as exc:
                    last = exc
                else:
                    if resp.is_success:
                        if not resp.json().get("delivered", True):
                            logger.info("edge did not deliver job %s: %s", payload.job_id, resp.text[:200])
                        return
                    if resp.status_code == 404:
                        # the edge no longer has the conversation; nothing a retry can fix
                        logger.warning("edge has no conversation for job %s; answer dropped", payload.job_id)
                        return
                    if 400 <= resp.status_code < 500:
                        raise RuntimeError(f"edge rejected the answer: HTTP {resp.status_code} {resp.text[:200]}")
                    last = RuntimeError(f"edge HTTP {resp.status_code}")
                if attempt < self._attempts:
                    await asyncio.sleep(self._backoff * attempt)
        raise RuntimeError(f"could not deliver answer for job {payload.job_id}: {last}")


# ------------------------------------------------------------------------------- consumer
def cited_transaction_ids(result: dict) -> list[str]:
    """Transaction ids the agent actually opened or filtered by, in first-seen order.

    >>> cited_transaction_ids({"tool_calls": [{"input": {"transaction_id": "T9"}},
    ...                                       {"input": {"site": "BRI"}},
    ...                                       {"input": {"transaction_id": "T2"}},
    ...                                       {"input": {"transaction_id": "T9"}}]})
    ['T9', 'T2']
    >>> cited_transaction_ids({"answer": "No tools were needed"})
    []
    """
    seen: list[str] = []
    for call in result.get("tool_calls") or []:
        value = (call.get("input") or {}).get("transaction_id")
        if value and value not in seen:
            seen.append(str(value))
    return seen


class TeamsQuestionConsumer:
    """The queue worker: takes question jobs off SQS and posts one answer per job to the edge.

    Example, Sam of the customer "acme" asks a question on the site BRI:
        SQS message body (a QuestionJob)
            job_id="j1"  tenant_id="teams-123"  customer_code="acme"  conversation_id="c1"
            sender_object_id="u-7"  sender_name="Sam"  site_id="BRI"
            question="How many picks were short today?"
        posted to the edge (an AnswerPayload)
            job_id="j1"  conversation_id="c1"  status="ok"  answer="Two items were short ..."
            tool_call_count=2  duration_seconds=6.4  provisional=False
        then the SQS message is deleted

    Read the methods in this order: `run_forever` -> `poll_once` -> `process_message` ->
    `_process_job`, which hands over with `self._question_handler.answer(job)`.
    The worker owns the message and the run ledger; what the answer is, the handler decides.
    """

    def __init__(self, *, sqs: SqsClient, queue_url: str, poster: AnswerPoster, ledger: RunLedger,
                 question_handler: QuestionHandler,
                 concurrency: int, visibility_seconds: int, wait_seconds: int = 20,
                 heartbeat_seconds: float | None = None, clock: Callable[[], float] = time.monotonic,
                 run_timeout_seconds: float | None = None):
        if concurrency < 1:
            raise ValueError("concurrency must be >= 1")
        if visibility_seconds < 30:
            raise ValueError("visibility_seconds must be >= 30 (the heartbeat runs at a third of it)")
        # A run that can outlive the message's visibility would be handed to a second consumer
        # while the first is still answering it, so the deadline must sit inside the window.
        if run_timeout_seconds is not None and run_timeout_seconds >= visibility_seconds:
            raise ValueError(f"run_timeout_seconds ({run_timeout_seconds}) must be below "
                             f"visibility_seconds ({visibility_seconds})")
        self._sqs, self._queue_url, self._poster = sqs, queue_url, poster
        self._ledger, self._question_handler = ledger, question_handler
        self._semaphore = asyncio.Semaphore(concurrency)
        self._concurrency = concurrency
        self._visibility, self._wait, self._clock = visibility_seconds, wait_seconds, clock
        # Extend well before the timeout expires: a third of it by default, so two extensions can be
        # lost to a network blip before SQS hands the message to another consumer.
        self._heartbeat_seconds = heartbeat_seconds if heartbeat_seconds is not None else visibility_seconds / 3
        self._in_flight: set[asyncio.Task] = set()

    @property
    def in_flight(self) -> int:
        """How many questions are being answered right now: (concurrency 4, 3 running) -> 3."""
        return len(self._in_flight)

    async def run_forever(self, stop: asyncio.Event) -> None:
        """Keep polling the queue until `stop` is set, then wait for the questions in flight.

        (queue empty) -> the 20 s long poll returns nothing, poll again ;
        (SQS unreachable) -> logged, 5 s pause, poll again ;
        (stop set while 2 questions run) -> no new poll, returns when both are answered
        """
        logger.info("Teams consumer started (concurrency=%d, visibility=%ds)", self._concurrency, self._visibility)
        while not stop.is_set():
            try:
                dispatched = await self.poll_once()
            except Exception:
                logger.exception("Teams consumer poll failed; retrying after a pause")
                dispatched = 0
                await asyncio.sleep(5)
            if not dispatched and not stop.is_set():
                await asyncio.sleep(0)  # long poll already waited; yield and go again
        logger.info("Teams consumer stopping; waiting for %d in-flight question(s)", len(self._in_flight))
        if self._in_flight:
            await asyncio.gather(*self._in_flight, return_exceptions=True)

    async def poll_once(self) -> int:
        """Receive up to the free slots and dispatch each message as a task. Returns how many.

        (concurrency 4, 1 running, 5 waiting in the queue) -> asks SQS for 3, starts 3, returns 3 ;
        (concurrency 4, 4 running) -> sleeps half a second, returns 0 ; (queue empty) -> 0
        """
        free = self._concurrency - len(self._in_flight)
        if free <= 0:
            await asyncio.sleep(0.5)
            return 0
        response = await asyncio.to_thread(
            self._sqs.receive_message,
            QueueUrl=self._queue_url,
            MaxNumberOfMessages=min(10, free),
            WaitTimeSeconds=self._wait,
            VisibilityTimeout=self._visibility,
            MessageAttributeNames=["All"],
        )
        messages = response.get("Messages") or []
        for message in messages:
            task = asyncio.create_task(self._guarded(message))
            self._in_flight.add(task)
            task.add_done_callback(self._in_flight.discard)
        return len(messages)

    async def _guarded(self, message: dict) -> None:
        """Process one message inside a concurrency slot; a failure is logged, never raised.

        (answer posted) -> None ; (edge unreachable) -> logged, the message stays in the queue
        and SQS shows it again after the visibility timeout
        """
        async with self._semaphore:
            try:
                await self.process_message(message)
            except Exception:
                logger.exception("Teams consumer: unhandled failure processing message %s",
                                 message.get("MessageId"))

    async def process_message(self, message: dict) -> None:
        """Answer one queued question exactly once; delete its message once the answer is delivered.

        (new job) -> runs, stores, posts, deletes ; (job done) -> re-posts the stored answer ;
        (job running elsewhere) -> leaves the message ; (edge unreachable) -> leaves the message ;
        (Body is not a QuestionJob, such as "{}" or broken JSON) -> logged and deleted, no answer
        """
        receipt = message["ReceiptHandle"]
        try:
            job = QuestionJob.model_validate_json(message.get("Body") or "")
        except ValidationError:
            logger.error("Teams consumer: dropping malformed job %s: %r", message.get("MessageId"),
                         (message.get("Body") or "")[:300])
            await self._delete(receipt)
            return

        # Every line of this job's processing names the job and its tenant, heartbeat included.
        with log_context.bind(request_id=job.job_id, tenant=job.customer_code):
            await self._process_job(job, receipt)

    async def _process_job(self, job: QuestionJob, receipt: str) -> None:
        """Claim, answer, store, post and delete one job, with the heartbeat running throughout.

        (claim "claimed") -> answer computed, stored in the run ledger, posted, message deleted ;
        (claim "running") -> nothing, another worker has it ;
        (claim "done") -> the stored answer is posted again, message deleted, no model call ;
        (post fails) -> the answer is already stored, the message stays for a retry
        """
        heartbeat = asyncio.create_task(self._heartbeat(receipt))
        started = self._clock()
        try:
            # Step 1: Claim the run before anything else, so that a redelivered message is never
            # answered twice: a claim another consumer holds is left for the queue to show again,
            # and a finished one is replayed from the ledger without asking the model.
            claim = await self._ledger.claim(job)
            if claim.outcome == "running":
                logger.info("Teams job %s is being answered by another consumer; leaving it",
                            job.job_id)
                return
            if claim.outcome == "done":
                await self._poster.post(AnswerPayload.model_validate(claim.stored))
                await self._delete(receipt)
                logger.info("Teams job %s re-posted from the run ledger", job.job_id)
                return
            # Step 2: Hand the job to the handler, then store its answer before posting it, so
            # that a post the edge never received is replayed from the ledger on redelivery
            # instead of being computed again.
            # `question_handler` is the role; in production `_amain` in app/teams_consumer.py
            # fills it with `TeamsQuestionHandler()`, so this call enters
            # `TeamsQuestionHandler.answer` in app/teams_question_steps.py; a test passes a fake.
            answered = await self._question_handler.answer(job)
            payload = answered.payload
            payload.duration_seconds = round(self._clock() - started, 1)
            await self._ledger.finish(job, payload)
            try:
                await self._poster.post(payload)  # raises -> message stays visible for a retry
            finally:
                # Step 3: A command's follow-up work starts only now, so it never delays the answer;
                # even when the post failed, since a retry replays the stored answer without the command
                await self._start_after_answer(job, answered.after_answer)
            await self._delete(receipt)
            logger.info("Teams job %s answered for %s in %.1fs (%s)", job.job_id, job.customer_code,
                        payload.duration_seconds, payload.status)
        finally:
            heartbeat.cancel()

    async def _start_after_answer(self, job: QuestionJob, follow_ups: tuple) -> None:
        """Start each follow-up a command handed back; a failing one never fails the job.

        (a command whose outcome carries one follow-up) -> it starts after the confirmation is
        posted ; (a question, follow_ups=[]) -> nothing ; (a follow-up raises) -> logged only
        """
        for follow_up in follow_ups:
            try:
                await follow_up()
            except Exception:  # noqa: BLE001 - the answer is out; a follow-up's failure is only logged
                logger.exception("Teams job %s: a follow-up of command %s failed", job.job_id,
                                 job.command.kind if job.command else "-")

    async def _heartbeat(self, receipt: str) -> None:
        """Keep the message hidden from other workers while its question is being answered.

        (visibility 120 s) -> every 40 s the message's timeout is set back to 120 s ;
        (one extension fails) -> warning, the next one retries ; (job finished) -> cancelled
        """
        try:
            while True:
                await asyncio.sleep(self._heartbeat_seconds)
                try:
                    await asyncio.to_thread(self._sqs.change_message_visibility, QueueUrl=self._queue_url,
                                            ReceiptHandle=receipt, VisibilityTimeout=self._visibility)
                except Exception:  # noqa: BLE001 - losing one extension is not fatal; the next tick retries
                    logger.warning("Teams consumer: visibility extension failed", exc_info=True)
        except asyncio.CancelledError:
            pass

    async def _delete(self, receipt: str) -> None:
        """Remove the message from the queue for good, so SQS never delivers it again."""
        await asyncio.to_thread(self._sqs.delete_message, QueueUrl=self._queue_url, ReceiptHandle=receipt)
