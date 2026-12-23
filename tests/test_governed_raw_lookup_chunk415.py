"""Chunk 415 (Gate 2 step J), acceptance test 37: a raw lookup by id needs no definition.

A transaction looked up by its id interprets no governed business term, so it is answered from
the authorized record alone, even when the dictionary has nothing published.
"""

from sqlalchemy import func, select

from app.agent.capabilities.spec import ToolSpec
from app.config.database import async_session
from app.persistence.models.business_dictionary import DictionaryMapping
from app.services.logspace_agent import tools as logspace_tools
from tests import test_log_lines_scope_chunk236 as chunk236

clean = chunk236.clean  # the chunk 236 fixture: its customer's transactions are wiped around


async def test_37_a_transaction_by_id_is_read_without_any_definition():
    # nothing is published for this customer: no definition could have been resolved
    async with async_session() as db:
        published = await db.scalar(select(func.count()).select_from(DictionaryMapping).where(
            DictionaryMapping.customer_code == chunk236.CC,
            DictionaryMapping.status == "published"))
    assert published == 0
    txn = await chunk236._plant("915", "BRI", ["request", "M3 ok"])
    assert await chunk236._timeline(chunk236.BRI, txn) == ["request", "M3 ok"]
    spec = next(ToolSpec.from_dict("logspace", raw) for raw in logspace_tools.LOGSPACE_TOOLS
                if raw["name"] == "get_transaction")
    assert spec.governed_definition is None
