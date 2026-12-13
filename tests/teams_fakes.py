"""Stand-ins for tests of the Teams queue worker and the Teams question handler.

The worker (`TeamsQuestionConsumer`) takes a run ledger and a handler:

    queue-only tests     `FakeQuestionHandler` and `StubRunLedger`, plain objects handed to one
                         worker, so two workers in one test never share anything
    handler tests        the real `TeamsQuestionHandler`, with the step functions it calls
                         replaced by `StubQuestionSteps` inside an explicit `with stub.applied():`

Nothing here patches anything outside such a `with` block, and nothing is applied automatically.
"""

from contextlib import contextmanager
from unittest import mock

from app.services.agent_runs.claims import Claim
from app.services.teams.consumer import JobAnswer
from app.services.teams.contracts import AnswerPayload

#: the step functions of app.teams_question_steps that `TeamsQuestionHandler` calls
HANDLER_STEPS = ("resolve_customer", "run_command", "check_access", "view_of_test_data", "load_history",
                 "progress_factory", "run_agent", "read_freshness", "record_exchange")


class StubRunLedger:
    """A `RunLedger` built from two functions; without them every job is new and nothing is stored."""

    def __init__(self, claim=None, finish=None):
        self._claim, self._finish = claim, finish

    async def claim(self, job) -> Claim:
        return Claim("claimed") if self._claim is None else await self._claim(job)

    async def finish(self, job, payload) -> None:
        if self._finish is not None:
            await self._finish(job, payload)


class FakeQuestionHandler:
    """A `QuestionHandler` that answers every job with one fixed sentence and counts the calls."""

    def __init__(self, answer: str = "ok", *, after_answer: tuple = ()):
        self.text, self.after_answer = answer, after_answer
        self.jobs: list = []

    async def answer(self, job) -> JobAnswer:
        self.jobs.append(job)
        payload = AnswerPayload(job_id=job.job_id, conversation_id=job.conversation_id, answer=self.text)
        return JobAnswer(payload, after_answer=self.after_answer)


class StubQuestionSteps:
    """The step functions a test hands in for the real handler; a missing one is a harmless default.

    They replace the functions of `app.teams_question_steps` only inside `with stub.applied():`.
    `claim_run` and `finish_run` are not handler steps: they become the worker's `ledger`.
    """

    def __init__(self, *, claim_run=None, resolve_customer=None, run_command=None, check_access=None,
                 view_of_test_data=None, load_history=None, progress_for=None, run_agent=None,
                 read_freshness=None, record_exchange=None, finish_run=None):
        self._given = dict(claim_run=claim_run, resolve_customer=resolve_customer, run_command=run_command,
                           check_access=check_access, view_of_test_data=view_of_test_data,
                           load_history=load_history, progress_for=progress_for, run_agent=run_agent,
                           read_freshness=read_freshness, record_exchange=record_exchange,
                           finish_run=finish_run)

    def swap(self, **steps) -> None:
        """Replace steps on a stand-in that is already wired: swap(check_access=refuse_everyone)."""
        unknown = set(steps) - set(self._given)
        if unknown:
            raise KeyError(f"not a question step: {sorted(unknown)}")
        self._given.update(steps)

    def given(self, name: str):
        """The function a test handed in for a step, so that a test can wrap it."""
        return self._given[name]

    @property
    def ledger(self) -> StubRunLedger:
        """The worker's ledger from the `claim_run` and `finish_run` this stand-in holds now."""
        return StubRunLedger(self._ledger_claim, self._ledger_finish)

    async def _ledger_claim(self, job) -> Claim:
        return await self._call("claim_run", Claim("claimed"), job)

    async def _ledger_finish(self, job, payload) -> None:
        await self._call("finish_run", None, job, payload)

    @contextmanager
    def applied(self):
        """Replace the handler's step functions with this stand-in's, until the block ends.

        with stub.applied(): await worker.poll_once() -> the handler calls the fakes ;
        after the block -> `app.teams_question_steps` holds its own functions again
        """
        from app import teams_question_steps

        with mock.patch.multiple(teams_question_steps, **{name: getattr(self, name) for name in HANDLER_STEPS}):
            yield self

    async def _call(self, name: str, default, *args, **kwargs):
        """The given step's result, or `default` when the test gave none: (no check_access) -> None."""
        step = self._given[name]
        return default if step is None else await step(*args, **kwargs)

    async def resolve_customer(self, tenant_id):
        return await self._call("resolve_customer", None, tenant_id)

    async def run_command(self, job, run_query=None):
        if self._given["run_command"] is None:
            raise RuntimeError("this test gave no command runner")
        return await self._given["run_command"](job)

    async def check_access(self, job):
        return await self._call("check_access", None, job)

    async def view_of_test_data(self, job):
        return await self._call("view_of_test_data", None, job)

    async def load_history(self, job, **kwargs):
        return await self._call("load_history", [], job, **kwargs)

    def progress_factory(self, job):
        step = self._given["progress_for"]
        return None if step is None else step(job)

    async def run_agent(self, job, history, progress=None):
        return await self._call("run_agent", {}, job, history, progress)

    async def read_freshness(self, customer_code):
        return await self._call("read_freshness", {}, customer_code)

    async def record_exchange(self, job, payload):
        await self._call("record_exchange", None, job, payload)
