"""The boundary between the Teams queue worker and the Teams question handler.

The worker delivers (queue, run ledger, post, delete) and makes one call, `handler.answer(job)`;
the handler decides the answer. Pinned here:

    queue-only   a fake handler and a fake ledger are all the worker needs; it calls them in
                 the order claim, answer, store, post, follow-ups, delete
    follow-ups   start even when the post fails; the message then stays
    running      a claim held elsewhere never reaches the handler
    isolation    two workers at the same time keep their own handlers; step fakes live only
                 inside `with stub.applied():`
    wiring       the entrypoint's worker is built from the real ledger and the real handler
"""

import asyncio

from app import teams_consumer as entrypoint
from app import teams_question_steps
from app.services.agent_runs.claims import Claim
from app.services.teams import consumer as c
from app.services.teams.run_ledger import TeamsRunLedger
from tests.teams_fakes import HANDLER_STEPS, FakeQuestionHandler, StubQuestionSteps, StubRunLedger
from tests.test_teams_consumer_chunk123 import FakePoster, FakeSqs, Harness, job

Q = "https://sqs.test/queue"


def worker(bodies, *, question_handler, ledger=None, poster=None, concurrency=2):
    sqs, poster = FakeSqs(bodies), poster or FakePoster()
    built = c.TeamsQuestionConsumer(sqs=sqs, queue_url=Q, poster=poster, ledger=ledger or StubRunLedger(),
                                    question_handler=question_handler, concurrency=concurrency, visibility_seconds=30,
                                    wait_seconds=0)
    return built, sqs, poster


async def drain(built, sqs) -> None:
    while sqs.pending:
        await built.poll_once()
    while built.in_flight:
        await asyncio.sleep(0.01)


async def test_the_worker_needs_only_a_handler_and_a_ledger_and_calls_them_in_delivery_order():
    events: list[str] = []

    async def follow_up():
        events.append("follow-up")

    class Handler(FakeQuestionHandler):
        async def answer(self, job_):
            events.append("answer")
            return await super().answer(job_)

    class Poster(FakePoster):
        async def post(self, payload):
            events.append("post")
            await super().post(payload)

    async def claim(job_):
        events.append("claim")
        return Claim("claimed")

    async def finish(job_, payload):
        events.append("store")

    built, sqs, poster = worker([job()],
                                question_handler=Handler("done", after_answer=(follow_up,)),
                                ledger=StubRunLedger(claim, finish), poster=Poster())
    await drain(built, sqs)
    assert events == ["claim", "answer", "store", "post", "follow-up"]
    assert [p.answer for p in poster.posted] == ["done"] and sqs.deleted == ["r0"]
    assert poster.posted[0].duration_seconds is not None, "the worker stamps how long delivery took"


async def test_follow_ups_start_when_the_post_fails_and_the_message_stays():
    ran: list[str] = []

    async def follow_up():
        ran.append("follow-up")

    stored: list[str] = []

    async def finish(job_, payload):
        stored.append(payload.answer)

    built, sqs, poster = worker([job()],
                                question_handler=FakeQuestionHandler("done", after_answer=(follow_up,)),
                                ledger=StubRunLedger(finish=finish), poster=FakePoster(fail=True))
    await drain(built, sqs)
    assert stored == ["done"] and ran == ["follow-up"]
    assert poster.posted == [] and sqs.deleted == []


async def test_a_claim_held_elsewhere_never_reaches_the_handler():
    async def running(job_):
        return Claim("running")

    handler = FakeQuestionHandler()
    built, sqs, poster = worker([job()], question_handler=handler,
                                ledger=StubRunLedger(claim=running))
    await drain(built, sqs)
    assert handler.jobs == [] and poster.posted == [] and sqs.deleted == []


async def test_a_finished_claim_is_replayed_without_the_handler():
    async def done(job_):
        return Claim("done", {"job_id": "job-1", "conversation_id": "conv-1", "answer": "stored"})

    handler = FakeQuestionHandler()
    built, sqs, poster = worker([job()], question_handler=handler,
                                ledger=StubRunLedger(claim=done))
    await drain(built, sqs)
    assert handler.jobs == []
    assert [p.answer for p in poster.posted] == ["stored"] and sqs.deleted == ["r0"]


async def test_two_workers_running_at_the_same_time_keep_their_own_handlers():
    one, sqs_one, poster_one = worker([job(job_id=f"a{i}") for i in range(3)],
                                      question_handler=FakeQuestionHandler("one"))
    two, sqs_two, poster_two = worker([job(job_id=f"b{i}") for i in range(3)],
                                      question_handler=FakeQuestionHandler("two"))
    await asyncio.gather(drain(one, sqs_one), drain(two, sqs_two))
    assert [p.answer for p in poster_one.posted] == ["one"] * 3
    assert [p.answer for p in poster_two.posted] == ["two"] * 3


async def test_step_fakes_live_only_inside_their_with_block():
    originals = {name: getattr(teams_question_steps, name) for name in HANDLER_STEPS}
    stub = StubQuestionSteps()
    with stub.applied():
        assert all(getattr(teams_question_steps, name) is not originals[name] for name in HANDLER_STEPS)
    assert all(getattr(teams_question_steps, name) is originals[name] for name in HANDLER_STEPS)
    # a harness that was built and drained leaves nothing behind either
    await Harness([job()]).drain()
    assert all(getattr(teams_question_steps, name) is originals[name] for name in HANDLER_STEPS)


async def test_the_real_handler_refuses_before_the_agent_and_returns_a_sentence():
    asked: list[str] = []

    async def bound(tenant_id):
        return "acme"

    async def refuse(job_):
        return "You have no access yet."

    async def run_agent(job_, history, progress=None):
        asked.append(job_.question)
        return {"answer": "must not run"}

    from app.services.teams.contracts import QuestionJob
    question = QuestionJob.model_validate_json(job())
    with StubQuestionSteps(resolve_customer=bound, check_access=refuse, run_agent=run_agent).applied():
        answered = await teams_question_steps.TeamsQuestionHandler().answer(question)
    assert answered.payload.status == "error" and answered.payload.answer == "You have no access yet."
    assert asked == [] and answered.after_answer == ()


async def test_the_real_startup_wires_the_real_ledger_and_handler_into_the_worker(monkeypatch):
    # `_amain` itself runs, with AWS, the edge, the ten loops and the worker's polling replaced:
    # nothing is received from a queue and nothing is posted
    started: list = []
    loops_started: list[str] = []
    sqs_calls: list[tuple] = []

    async def run_forever(self, stop):
        started.append(self)

    def loop_named(name):
        async def loop(stop):
            loops_started.append(name)
        return loop

    class Engine:
        disposed = False

        async def dispose(self):
            Engine.disposed = True

    loop_names = [name for name in vars(entrypoint) if name.startswith("_") and name.endswith("_loop")]
    # the eleventh: the Floor page, chunk 426; the twelfth: its nights before last night, chunk 430
    assert len(loop_names) == 12
    for name in loop_names:
        monkeypatch.setattr(entrypoint, name, loop_named(name))
    monkeypatch.setattr(c.TeamsQuestionConsumer, "run_forever", run_forever)
    monkeypatch.setattr(entrypoint, "setup_logging", lambda: None)
    monkeypatch.setattr(entrypoint, "engine", Engine())
    monkeypatch.setattr(entrypoint.boto3, "client", lambda *a, **kw: sqs_calls.append((a, kw)) or object())
    monkeypatch.setattr(entrypoint.settings, "teams_sqs_queue_url", "https://sqs.test/queue")
    monkeypatch.setattr(entrypoint.settings, "teams_edge_answers_url", "https://edge.test/internal/answers")
    monkeypatch.setattr(entrypoint.settings, "teams_edge_shared_secret", "test-secret")

    await entrypoint._amain()

    assert len(started) == 1, "exactly one worker is built and started"
    built = started[0]
    assert isinstance(built._ledger, TeamsRunLedger)
    assert isinstance(built._question_handler, teams_question_steps.TeamsQuestionHandler)
    assert built._queue_url == "https://sqs.test/queue" and isinstance(built._poster, c.HttpAnswerPoster)
    assert built._concurrency == entrypoint.settings.teams_consumer_concurrency
    assert sorted(loops_started) == sorted(loop_names), "every background loop is started beside it"
    assert len(sqs_calls) == 1 and sqs_calls[0][0] == ("sqs",)
    assert Engine.disposed, "the database pool is closed when the process stops"
    assert callable(entrypoint.main), "python -m app.teams_consumer still has its entry"
