"""The delivery guarantees of the Teams queue worker, pinned by what can be observed from outside.

Written before the worker and the Teams question handler were split, passed on the code as it
was, and kept unchanged across the split: every assertion reads the queue, the posts, the run
ledger or a call count, never how the worker is built.

    command, post fails   the reply is already stored, the follow-up ran once, message kept
    then redelivered      stored reply posted; command and follow-up not run again; deleted now
    claim "running"       nothing answered, nothing posted, nothing deleted
    one normal job        claim, answer, store, post, delete, in that order
    two workers           each answers with its own fakes, one after the other
    reply cannot be built a command's follow-up still runs once, and an error sentence is posted
"""

from app.services.teams.command_outcome import CommandOutcome
from app.services.teams.contracts import Command
from tests.test_agent_run_claims_chunk156 import MemoryClaims
from tests.test_teams_consumer_chunk123 import FakePoster, Harness, job

SET_USER = Command(kind="access_set_user", by="A", payload={"object_id": "x"})


class CountedCommand:
    """A command runner that answers with a real `CommandOutcome` carrying one follow-up."""

    def __init__(self):
        self.runs = 0
        self.follow_ups = 0

    async def __call__(self, job_) -> CommandOutcome:
        self.runs += 1
        return CommandOutcome("created X", after_answer=(self._follow_up,))

    async def _follow_up(self) -> None:
        self.follow_ups += 1


async def test_a_command_whose_post_fails_is_stored_and_its_follow_up_runs_once_and_the_message_stays():
    ledger, command = MemoryClaims(), CountedCommand()
    h = Harness([job(job_id="cmd", command=SET_USER)], poster=FakePoster(fail=True), claims=ledger)
    h.steps.swap(run_command=command)
    await h.drain()
    status, stored = ledger.rows["cmd"]
    assert status == "done" and stored["answer"] == "created X", "the reply is stored before the post"
    assert (command.runs, command.follow_ups) == (1, 1), "the follow-up runs even when the post fails"
    assert h.poster.posted == [] and h.sqs.deleted == [], "the message stays for a retry"


async def test_a_redelivered_command_replays_the_stored_reply_without_running_the_command_again():
    ledger, command = MemoryClaims(), CountedCommand()
    first = Harness([job(job_id="cmd", command=SET_USER)], poster=FakePoster(fail=True), claims=ledger)
    first.steps.swap(run_command=command)
    await first.drain()
    assert first.sqs.deleted == []

    second = Harness([job(job_id="cmd", command=SET_USER)], claims=ledger)
    second.steps.swap(run_command=command)
    await second.drain()
    assert (command.runs, command.follow_ups) == (1, 1), "a retry of the delivery is not a second command"
    assert [p.answer for p in second.poster.posted] == ["created X"]
    assert second.sqs.deleted == ["r0"], "deleted only after the replay was posted"


async def test_a_claim_that_is_already_running_answers_nothing_posts_nothing_and_deletes_nothing():
    ledger, command = MemoryClaims(), CountedCommand()
    ledger.rows["busy"] = ("running", None)
    ledger.rows["busy-cmd"] = ("running", None)
    h = Harness([job(job_id="busy"), job(job_id="busy-cmd", command=SET_USER)], claims=ledger)
    h.steps.swap(run_command=command)
    await h.drain()
    assert h.agent_calls == [] and h.history_calls == [] and h.recorded == []
    assert (command.runs, command.follow_ups) == (0, 0)
    assert h.poster.posted == [] and h.sqs.deleted == []
    assert ledger.rows["busy"] == ("running", None), "the other consumer's claim is left as it was"


async def test_one_job_is_claimed_answered_stored_posted_and_deleted_in_that_order():
    events: list[str] = []

    class RecordingClaims(MemoryClaims):
        async def claim(self, job_):
            events.append("claim")
            return await super().claim(job_)

        async def finish(self, job_, payload):
            events.append("store")
            await super().finish(job_, payload)

    class RecordingPoster(FakePoster):
        async def post(self, payload):
            events.append("post")
            await super().post(payload)

    async def agent(code, question, history):
        events.append("answer")
        return {"answer": "ok"}

    h = Harness([job()], agent=agent, poster=RecordingPoster(), claims=RecordingClaims())
    delete = h.sqs.delete_message
    h.sqs.delete_message = lambda **kw: (events.append("delete"), delete(**kw))[1]
    await h.drain()
    assert events == ["claim", "answer", "store", "post", "delete"]


async def test_two_workers_in_one_test_each_answer_with_their_own_fakes():
    async def says_one(code, question, history):
        return {"answer": "one"}

    async def says_two(code, question, history):
        return {"answer": "two"}

    first = Harness([job(job_id="a")], agent=says_one)
    second = Harness([job(job_id="b")], agent=says_two)
    await first.drain()
    await second.drain()
    # the first worker gets one more message after the second was built and used
    first.sqs.pending.append({"MessageId": "m9", "ReceiptHandle": "r9", "Body": job(job_id="c")})
    await first.drain()
    assert [p.answer for p in first.poster.posted] == ["one", "one"], "building `second` changed nothing here"
    assert [p.answer for p in second.poster.posted] == ["two"]
    assert len(first.agent_calls) == 2 and len(second.agent_calls) == 1


async def test_a_command_whose_reply_cannot_be_built_still_runs_its_follow_up_once():
    # the command did its work and handed back a follow-up, but its reply carries a block the
    # answer contract refuses: the person gets the error sentence, and the follow-up still runs
    ran: list[str] = []

    async def follow_up():
        ran.append("follow-up")

    async def run_command(job_):
        return CommandOutcome("created X", blocks=({"type": "no-such-block"},), after_answer=(follow_up,))

    h = Harness([job(job_id="cmd", command=SET_USER)], claims=MemoryClaims())
    h.steps.swap(run_command=run_command)
    await h.drain()
    posted = h.poster.posted[0]
    assert posted.status == "error" and posted.answer.startswith("Could not record that")
    assert ran == ["follow-up"], "work the command asked for is not lost with the reply"
    assert h.sqs.deleted == ["r0"]
