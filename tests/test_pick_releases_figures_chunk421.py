"""Chunk 421: the web Pick releases page reads its checked figures from the backend (owner,
23 Dec 2026, Q1 a).

The browser keeps its feed, charts and filter chips, but its fill rate, shortages per unit, outcome
split and delivery, customer and item figures come from `GET /api/v1/analytics/pick-releases/
figures`, the same reads the Teams Releases page uses: every line of the window, the rule checked,
each line's unit and customer as at its own time. A refused rule withholds them.
"""

from datetime import timedelta

import pytest

from app.api.v1 import pick_releases as api
from app.config.database import async_session
from tests.test_fill_rate_everywhere_chunk420 import CC, T0, _plant_releases, wipe_analytics

WINDOW = {"start": T0 - timedelta(hours=1), "end": T0 + timedelta(hours=1)}


async def _figures(**filters):
    async with async_session() as db:
        return await api.pick_release_figures(**WINDOW, site=None, customer=CC, db=db,
                                              **{"transaction": None, "picker": None,
                                                 "item": None, "customer_name": None, **filters})


async def test_the_web_gets_the_same_checked_figures_as_teams():
    await _plant_releases([("BREAD", 10, 8, 0, "item-BREAD"), ("MILK", 10, 12, 30, "item-MILK")],
                          units={"item-BREAD": "EA", "item-MILK": "EA"})
    out = await _figures()
    assert out["withheld"] is False
    assert out["totals"]["fillRate"] == pytest.approx(0.9)
    assert out["totals"]["unitsShort"] == {"EA": 2.0}
    assert (out["split"]["exact"], out["split"]["over"], out["split"]["partial"]) == (0, 1, 1)
    assert [c["customer"] for c in out["customers"]] == ["Hotel Grand"]
    assert out["items_short"] == {"item-BREAD": {"EA": 2.0}}
    await wipe_analytics(CC)


async def test_the_chips_filter_the_figures_by_field_and_by_customer():
    await _plant_releases([("BREAD", 10, 8, 0, "item-BREAD"), ("MILK", 10, 12, 30, "item-MILK")],
                          units={"item-BREAD": "EA", "item-MILK": "EA"})
    milk = await _figures(item="item-MILK")
    assert milk["totals"]["fillRate"] == 1.0 and milk["totals"]["unitsShort"] == {}
    nobody = await _figures(customer_name="Hotel Other")
    assert nobody["totals"]["lines"] == 0 and nobody["customers"] == []
    await wipe_analytics(CC)


async def test_a_refused_rule_withholds_every_figure():
    from sqlalchemy import update

    from app.persistence.models.analytics_settlement import AnalyticsSettlement
    from tests import test_fill_rate_report_chunk410 as chunk410

    await _plant_releases([("BREAD", 10, 8, 0, "item-BREAD")], units={"item-BREAD": "EA"})
    async with async_session() as db:
        await db.execute(update(AnalyticsSettlement).where(
            AnalyticsSettlement.customer_code == CC).values(
                definition=chunk410._with_value("picked", statuses=[])))
        await db.commit()
    out = await _figures()
    assert out["withheld"] is True and out["totals"] is None and out["customers"] == []
    await wipe_analytics(CC)


async def test_r1_a_window_without_a_time_zone_is_refused_plainly():
    from fastapi import HTTPException

    async with async_session() as db:
        with pytest.raises(HTTPException) as refused:
            await api.pick_release_figures(start=T0.replace(tzinfo=None), end=WINDOW["end"],
                                           site=None, transaction=None, picker=None, item=None,
                                           customer_name=None, customer=CC, db=db)
    assert refused.value.status_code == 400
