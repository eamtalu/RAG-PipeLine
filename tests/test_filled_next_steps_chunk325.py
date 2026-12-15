"""Chunk 325 (owner, 10 Dec 2026): the What to do next steps name the issue's own facts, the
stock agent's count advice says a recount comes before any correction, and an item short only by
rounding dust is no chronic short.

Pinned here
-----------
    advice     a count gap's advice: recount first, correct only if the recount confirms it
    tolerance  chronic shorts ignore releases short by less than 0.01 of a unit (a LIME short by
               0.00004 on each of 9 releases was raised as an issue on live data, 10 Dec 2026)
    fields     every default step uses only fields the page can fill; a list naming an unknown
               field is refused; the catalogue has ChatGPT's actions, none of them connected
"""
import pytest

from app.services.advisories import next_steps
from app.services.advisories.agents import stock


def test_a_count_gap_advises_a_recount_before_any_correction():
    assert stock.recount_advice("Peach", "C02A") == (
        "Recount Peach at C02A. Request a stock correction only if the recount confirms the gap.")
    assert stock.recount_advice(None, "C02A", item="102014") == (
        "Recount item 102014 at C02A. Request a stock correction only if the recount confirms the gap.")


async def test_chronic_shorts_ignore_releases_short_only_by_rounding(monkeypatch):
    asked = {}

    async def reading(db, args, customer_code):
        asked.update(args)
        return {"rows": [{"dimensions": ["100944", "EGGS", "BRI", "701"], "rows": 66, "shortfall": "-576"}]}

    monkeypatch.setattr(stock, "aggregate_releases", reading)
    from datetime import datetime, timezone
    found = (await stock.chronic_shorts(None, "cc", datetime(2026, 12, 10, tzinfo=timezone.utc))).rows
    assert asked["where"] == ["shortfall<-0.01"]
    assert [(f["item"], f["releases"]) for f in found] == [("100944", 66)]


def test_every_default_step_uses_only_fields_the_page_can_fill():
    for kind, steps in next_steps.DEFAULTS.items():
        for step in steps:
            for words in (step.title, step.line or ""):
                assert next_steps.fields_in(words) <= set(next_steps.FIELDS), (kind, words)
    # the count gap's main step names the item, the place and both figures
    first = next_steps.DEFAULTS["count_gap"][0]
    assert first.title == "Recount {item} at {location}" and first.action == "wms_recount_task"
    assert next_steps.DEFAULTS["empty_location"][0].action == "check_reserve_stock"


def test_the_catalogue_has_the_new_actions_none_connected():
    for key in ("check_reserve_stock", "view_affected_picks", "view_orders_at_risk", "view_dispatch_blockers",
                "view_eligible_orders", "escalate_to_quality", "trace_affected_orders"):
        assert next_steps.ACTIONS[key].is_connected is False and next_steps.ACTIONS[key].how


async def test_a_list_naming_an_unknown_field_is_refused():
    with pytest.raises(ValueError, match="unknown field"):
        next_steps._checked("count_gap", [{"title": "Recount {shelf}", "action": "wms_recount_task"}])
    assert next_steps._checked("count_gap", [{"title": "Recount {item} at {location}", "action": "wms_recount_task"}])
