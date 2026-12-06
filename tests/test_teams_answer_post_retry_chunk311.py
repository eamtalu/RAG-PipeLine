"""Chunk 311: a failed answer post keeps the queue message; an answer the edge already has is final.

Review follow-up (e), answers lost on retry. The edge closed the job first and stored the answer
second, so a failed second write left a closed job with no answer; this consumer's retry then
heard 200 delivered=false reason=job_not_open, deleted the message, and the page showed "expired".
The edge now stores the answer and closes the job in one conditional write (edge step 105).

Pinned here with the real HttpAnswerPoster over an in-process fake edge (no network, no SQS):

    5xx / network  every attempt fails -> post raises -> the message is NOT deleted
    job_not_open   final: the message is deleted, logged at info, no error
    redelivery     the stored answer is replayed from the run ledger; the agent never runs again
    the pair       a one-off failed save on the step-105 edge is healed by the poster's own retry;
                   on the edge before step 105 the same blip loses the answer (why the edge ships)
"""

import logging

import httpx
import pytest

from app.services.teams import consumer as c
from tests.test_agent_run_claims_chunk156 import MemoryClaims
from tests.test_teams_consumer_chunk123 import Harness, job

EDGE_URL = "https://edge.test/internal/answers"


class FakeEdge:
    """POST /internal/answers and the page's poll, over a dict of jobs.

    `atomic=True` is the step-105 edge (answer and close in one write); `atomic=False` is the edge
    before it (close first, store second). `failed_saves` makes that many answer writes fail.
    """

    def __init__(self, *, atomic: bool, failed_saves: int = 0, down: bool = False):
        self.atomic, self.failed_saves, self.down = atomic, failed_saves, down
        self.jobs: dict[str, dict] = {}
        self.posts = 0

    def open(self, job_id: str) -> None:
        self.jobs[job_id] = {"status": "open", "answer": None}

    def poll(self, job_id: str) -> str:
        row = self.jobs[job_id]
        if row["status"] == "open":
            return "pending"
        return "answered" if row["answer"] is not None else "expired"

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.posts += 1
        if self.down:
            raise httpx.ConnectError("edge unreachable", request=request)
        body = httpx.Response(200, content=request.content).json()
        row = self.jobs.get(body["job_id"])
        if row is None or row["status"] != "open":
            return httpx.Response(
                200, json={"job_id": body["job_id"], "delivered": False, "reason": "job_not_open"}
            )
        if not self.atomic:
            row["status"] = "closed"  # the old edge closed before it stored
        if self.failed_saves > 0:
            self.failed_saves -= 1
            return httpx.Response(500, text="Internal Server Error")
        row["status"], row["answer"] = "closed", body["answer"]
        return httpx.Response(200, json={"job_id": body["job_id"], "delivered": True, "reason": "stored"})


@pytest.fixture
def edge_transport(monkeypatch):
    """Route the poster's httpx client to whichever FakeEdge the test installs."""
    current: dict[str, FakeEdge] = {}
    real_client = httpx.AsyncClient

    def client_on_the_fake_edge(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(lambda request: current["edge"].handle(request))
        return real_client(*args, **kwargs)

    monkeypatch.setattr(c.httpx, "AsyncClient", client_on_the_fake_edge)

    def install(edge: FakeEdge) -> FakeEdge:
        current["edge"] = edge
        edge.open("job-1")
        return edge

    return install


def poster(attempts: int = 3) -> c.HttpAnswerPoster:
    return c.HttpAnswerPoster(EDGE_URL, "s3cret", attempts=attempts, backoff_seconds=0)


async def test_a_5xx_on_every_attempt_raises_and_the_message_stays(edge_transport):
    edge = edge_transport(FakeEdge(atomic=True, failed_saves=99))
    h = Harness([job()], poster=poster(attempts=2), claims=MemoryClaims())
    await h.drain()
    assert edge.posts == 2
    assert h.sqs.deleted == [], "a failed delivery must leave the message for SQS to redeliver"


async def test_an_unreachable_edge_raises_and_the_message_stays(edge_transport):
    edge = edge_transport(FakeEdge(atomic=True, down=True))
    with pytest.raises(RuntimeError, match="could not deliver answer for job job-1"):
        await poster(attempts=2).post(c.AnswerPayload(job_id="job-1", conversation_id="conv-1",
                                                      answer="x"))
    h = Harness([job()], poster=poster(attempts=2))
    await h.drain()
    assert edge.posts == 4 and h.sqs.deleted == []


async def test_job_not_open_is_final_the_message_is_deleted_at_info(edge_transport, caplog):
    edge = edge_transport(FakeEdge(atomic=True))
    edge.jobs["job-1"] = {"status": "closed", "answer": "Already shown."}
    h = Harness([job()], poster=poster(), claims=MemoryClaims())
    with caplog.at_level(logging.INFO, logger=c.__name__):
        await h.drain()
    assert edge.posts == 1 and h.sqs.deleted == ["r0"]
    assert [r.levelno for r in caplog.records if "job_not_open" in r.getMessage()] == [logging.INFO]
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert edge.poll("job-1") == "answered"


async def test_a_redelivered_message_replays_the_stored_answer_without_the_agent(edge_transport):
    ledger = MemoryClaims()
    edge = edge_transport(FakeEdge(atomic=True, failed_saves=99))
    first = Harness([job()], poster=poster(attempts=2), claims=ledger)
    await first.drain()
    assert first.sqs.deleted == [] and edge.poll("job-1") == "pending"

    edge.failed_saves = 0  # the edge recovers; SQS shows the message again
    second = Harness([job()], poster=poster(), claims=ledger)
    await second.drain()
    assert second.agent_calls == [], "the ledger's answer is re-posted; the model is not asked again"
    assert second.sqs.deleted == ["r0"]
    assert edge.jobs["job-1"]["answer"] == "Because the location was empty."
    assert edge.poll("job-1") == "answered"


async def test_on_the_step_105_edge_a_failed_save_is_healed_by_the_posters_retry(edge_transport):
    edge = edge_transport(FakeEdge(atomic=True, failed_saves=1))
    h = Harness([job()], poster=poster(), claims=MemoryClaims())
    await h.drain()
    assert edge.posts == 2 and h.sqs.deleted == ["r0"]
    assert edge.poll("job-1") == "answered"


async def test_on_the_edge_before_step_105_the_same_blip_loses_the_answer(edge_transport):
    # why the edge change must ship: nothing on this side can recover an answer the old edge
    # refuses with job_not_open after closing the job without it
    edge = edge_transport(FakeEdge(atomic=False, failed_saves=1))
    h = Harness([job()], poster=poster(), claims=MemoryClaims())
    await h.drain()
    assert edge.posts == 2 and h.sqs.deleted == ["r0"]
    assert edge.poll("job-1") == "expired"
