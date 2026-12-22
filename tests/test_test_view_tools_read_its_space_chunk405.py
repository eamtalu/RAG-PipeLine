"""Chunk 405: in Test view the data tools read the test space their scope names.

Seen on dev, 22 December 2026: in Test view the person's data scope is the linked test space,
but every data tool was told the live space. A table read for the scope's own customer and then
asked for the live customer's rows (the release definitions) returned nothing, so every release
question in Test view answered "no settlement called 'pick_release'". The tools now read the space
the scope names; the request still belongs to the live customer for quotas, usage and traces.
"""

import json

import pytest
from sqlalchemy import delete

from app.config.database import async_session
from app.persistence.models.customer import Customer
from app.services.analytics_agent.namespaces import analytics_namespace
from app.services.scoped_data import DataScope
from tests.agent_helpers import context_for, request_for
from tests.golden import plant

LIVE, TEST = "test_c405_live", "test_c405_test"
SHORTS = {"group_by": ["item_number"], "where": ["shortfall<0"],
          "start": "2026-09-18T04:44:42+00:00", "end": "2026-09-18T07:44:42+00:00"}


@pytest.fixture
async def spaces():
    """A live space with no release data, and its test space with the planted releases."""
    async def wipe():
        await plant.wipe_analytics(TEST)
        async with async_session() as db:
            await db.execute(delete(Customer).where(Customer.customer_code == LIVE))
            await db.commit()

    await wipe()
    async with async_session() as db:
        db.add(Customer(customer_code=LIVE, name="live", timezone="Europe/London"))
        await db.commit()
    await plant.plant_analytics(TEST)
    yield
    await wipe()


def _asked_in(scope: DataScope):
    """The live customer's request, read inside the given scope, as Teams builds it."""
    return request_for(LIVE, "which items were short?", data_scope=scope)


async def test_a_release_question_in_test_view_reads_the_test_space(spaces):
    runner = analytics_namespace(async_session).runner
    out = json.loads(await runner(context_for(LIVE), _asked_in(DataScope.for_system(TEST)),
                                  "aggregate_releases", SHORTS))
    assert "error" not in out, out
    assert out["settlement"] == "pick_release"
    assert [row["dimensions"] for row in out["rows"]] == [["100230"], ["104568"]]  # the short items


async def test_describing_the_releases_in_test_view_lists_the_test_space_settlement(spaces):
    runner = analytics_namespace(async_session).runner
    out = json.loads(await runner(context_for(LIVE), _asked_in(DataScope.for_system(TEST)),
                                  "describe_releases", {}))
    assert [s["settlement"] for s in out["settlements"]] == ["pick_release"]


async def test_the_live_view_still_reads_the_live_space(spaces):
    runner = analytics_namespace(async_session).runner
    out = json.loads(await runner(context_for(LIVE), _asked_in(DataScope.for_system(LIVE)),
                                  "aggregate_releases", SHORTS))
    assert "no settlement" in out["error"]  # the live space has no release data in this test
