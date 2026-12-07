"""Conversation memory for the Teams bot: bounded, per conversation, per tenant.

An earlier answer comes back with the data calls its run made (chunk 261), read from that run's
record, so a follow-up such as "and yesterday?" can be read in the light of the earlier question
(the person, the measure, the period). The calls' results are not kept here: figures from an
earlier turn are stale, and a new answer needs data fetched in its own turn.
"""

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.persistence.models.agent_trace import AgentTrace
from app.persistence.repositories.teams_repository import ExchangeDetails, TeamsConversationRepository
from app.services.scoped_data.narrowing import HistorySites

#: At most this many data calls of one earlier answer are replayed, the last ones it made.
MAX_DATA_CALLS = 3
#: Tool families that draw or act; their calls say nothing about which data an answer used.
NOT_DATA = frozenset({"presentation", "actions"})


def data_calls_of(tool_calls: list[dict]) -> list[dict]:
    """The calls of one run that read data: answered without an error, with arguments, not a
    drawing or an action; the last MAX_DATA_CALLS of them.

    >>> data_calls_of([{"namespace": "analytics", "name": "wms_activity", "args": {"days": 10}, "ok": True},
    ...                {"namespace": "presentation", "name": "show_table", "args": {"title": "x"}, "ok": True},
    ...                {"namespace": "analytics", "name": "describe_releases", "args": {}, "ok": True}])
    [{'name': 'wms_activity', 'args': {'days': 10}}]
    """
    kept = [{"name": c["name"], "args": dict(c.get("args") or {})}
            for c in tool_calls or []
            if c.get("ok") and c.get("args") and c.get("namespace") not in NOT_DATA]
    return kept[-MAX_DATA_CALLS:]


class ConversationMemory:
    def __init__(self, db: AsyncSession, *, max_turns: int):
        self._db = db
        self._repo = TeamsConversationRepository(db)
        self._max_turns = max_turns

    async def history(self, conversation_id: str, customer_code: str, *, test_label: str | None = None,
                      sites: HistorySites | None = None) -> list[dict]:
        """The last turns, oldest first, at most max_turns entries, of the sites given when given;
        an earlier answer carries the data calls of its run as data_calls.

        (conv with "logins of Ongard" answered by wms_activity(user OPRACHASUK)) ->
        [{role user, ...}, {role assistant, content, data_calls: [{name wms_activity, args}]}] ;
        (turns on LON then BRI, sites of a BRI question) -> the BRI turns only ; (no sites may be shown) -> []
        """
        # Step 1: Read the turns of the asker's mode only (step 90), and of the sites the question
        # may see (chunk 319), so an answer from another mode or site is never read back
        if sites is not None and sites.is_empty:
            return []
        where = {} if sites is None else dict(sites=sites.site_ids, every_site=sites.every_site,
                                              with_all_sites_turns=sites.with_all_sites_turns)
        turns = await self._repo.recent_turns(conversation_id, customer_code, limit=self._max_turns,
                                              test_label=test_label, **where)
        # Step 2: The runs behind the answers, by job id and for this customer only, so a job id
        # of another customer can never lend its calls to this conversation
        job_ids = {t["job_id"] for t in turns if t["role"] == "assistant" and t.get("job_id")}
        calls_by_job = await self._calls_by_job(customer_code, job_ids) if job_ids else {}
        # Step 3: The turns as the runtime reads them; only an answer carries its data calls
        out = []
        for turn in turns:
            item = {"role": turn["role"], "content": turn["content"]}
            calls = calls_by_job.get(turn.get("job_id")) if turn["role"] == "assistant" else None
            if calls:
                item["data_calls"] = calls
            out.append(item)
        return out

    async def _calls_by_job(self, customer_code: str, job_ids: set[str]) -> dict[str, list[dict]]:
        """The data calls of each job's latest run record."""
        rows = (await self._db.execute(
            select(AgentTrace.request_id, AgentTrace.tool_calls)
            .where(AgentTrace.customer_code == customer_code, AgentTrace.request_id.in_(job_ids))
            .order_by(AgentTrace.started_at))).all()
        return {request_id: data_calls_of(tool_calls) for request_id, tool_calls in rows}

    async def record(self, conversation_id: str, customer_code: str, *, question: str, answer: str,
                     job_id: str | None, details: ExchangeDetails | None = None) -> None:
        await self._repo.append_exchange(conversation_id, customer_code, question=question,
                                         answer=answer, job_id=job_id, details=details)
