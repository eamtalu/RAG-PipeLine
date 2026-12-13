"""The Teams queue worker's run ledger: one row per job in Postgres, so a job is answered once.

`TeamsQuestionConsumer` (app/services/teams/consumer.py) claims a job here before any work and
stores the answer here before posting it. SQS may deliver a message twice, or show it again after
a post that failed; the second delivery finds the row and replays the stored answer instead of
asking the model, or running a command, a second time.
"""

from datetime import datetime, timedelta, timezone

from app.config.database import async_session
from app.services.agent_runs import claims
from app.services.agent_runs.claims import Claim
from app.services.teams.contracts import AnswerPayload, QuestionJob
from app.settings import settings


class TeamsRunLedger:
    """The `RunLedger` of the Teams worker, kept in the `agent_runs` table."""

    async def claim(self, job: QuestionJob) -> Claim:
        """Claim the job's run; a claim older than the visibility window counts as dead.

        (new job) -> Claim("claimed") ; (same job again while running) -> Claim("running") ;
        (same job after `finish`) -> Claim("done", stored=the payload as JSON)
        """
        async with async_session() as db:
            claim = await claims.try_claim(
                db, request_id=job.job_id, customer_code=job.customer_code, channel="teams",
                now=datetime.now(timezone.utc),
                stale_after=timedelta(seconds=settings.teams_sqs_visibility_seconds))
            await db.commit()
            return claim

    async def finish(self, job: QuestionJob, payload: AnswerPayload) -> None:
        """Store the answer on the job's row, so that a message delivered again replays it.

        (job j1, payload answer="Two items were short ...") -> the row of j1 holds the payload as
        JSON ; a later claim(j1) -> Claim("done", stored=that payload)
        """
        async with async_session() as db:
            await claims.finish(db, request_id=job.job_id, result=payload.model_dump(mode="json"),
                                now=datetime.now(timezone.utc))
            await db.commit()
