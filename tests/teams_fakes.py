"""A stand-in for the steps of one Teams question, for tests of the queue worker.

`TeamsQuestionConsumer` takes one `QuestionSteps` object; a test passes only the steps it cares
about and every other step does the least possible: the run is claimed, access is allowed, there
is no history, no progress and no test data.
"""

from app.services.agent_runs.claims import Claim


class StubQuestionSteps:
    """`QuestionSteps` built from the functions a test hands in; a missing one is a harmless default."""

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

    async def _call(self, name: str, default, *args, **kwargs):
        """The given step's result, or `default` when the test gave none: (no check_access) -> None."""
        step = self._given[name]
        return default if step is None else await step(*args, **kwargs)

    async def claim_run(self, job):
        return await self._call("claim_run", Claim("claimed"), job)

    async def resolve_customer(self, tenant_id):
        return await self._call("resolve_customer", None, tenant_id)

    async def run_command(self, job):
        if self._given["run_command"] is None:
            raise RuntimeError("this test gave no command runner")
        return await self._given["run_command"](job)

    async def check_access(self, job):
        return await self._call("check_access", None, job)

    async def view_of_test_data(self, job):
        return await self._call("view_of_test_data", None, job)

    async def load_history(self, job, **kwargs):
        return await self._call("load_history", [], job, **kwargs)

    def progress_for(self, job):
        step = self._given["progress_for"]
        return None if step is None else step(job)

    async def run_agent(self, job, history, progress=None):
        return await self._call("run_agent", {}, job, history, progress)

    async def read_freshness(self, customer_code):
        return await self._call("read_freshness", {}, customer_code)

    async def record_exchange(self, job, payload):
        await self._call("record_exchange", None, job, payload)

    async def finish_run(self, job, payload):
        await self._call("finish_run", None, job, payload)
