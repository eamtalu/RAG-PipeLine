"""Chunk 324 (owner, 9 Dec 2026): each kind of issue has its own "What to do next" list, kept in
the database per company and site, and carried to the Issues page inside the ADVISORIES row.

Every step names the action it would take, from one catalogue. Today every step is drawn as a
marked placeholder; the catalogue says which actions already exist and how the others would be
built (docs/issue-next-steps.md).

Pinned here
-----------
    defaults   every kind has a default list, and every step names a catalogue action
    payload    a site's own list wins, then the company's, then the default
    company    another company's lists never reach this company's row
    replace    a list is replaced whole and in order; a bad kind, action or empty title is refused
    row        the ADVISORIES row carries next_steps, with the catalogue
"""
import json

import pytest
from sqlalchemy import delete, select

from app.config.database import async_session
from app.persistence.models.advisory import IssueNextStep
from app.services.advisories import kinds
from app.services.advisories import mirror as advisories_mirror
from app.services.advisories import next_steps
from app.services.teams.mirror import InMemoryMirrorWriter
from tests.company_fixtures import COMPANY
from tests.test_advisories_chunk179 import CC, NOW, _customer  # noqa: F401  (autouse fixture)

OTHER = "702"


def _row(kind, title, *, site=None, position=0, action=None, line=None):
    return IssueNextStep(customer_code=CC, company=COMPANY, site_id=site, kind=kind, position=position,
                         title=title, line=line, action=action)


def test_every_kind_has_a_default_list_and_every_step_names_a_catalogue_action():
    for spec in kinds.KINDS:
        steps = next_steps.DEFAULTS[spec.kind]
        assert steps, spec.kind
        for step in steps:
            assert step.title and step.action in next_steps.ACTIONS, (spec.kind, step)
    # the catalogue says which actions exist today and how the others would be built
    for key, action in next_steps.ACTIONS.items():
        assert action.label and action.how, key


def test_a_sites_own_list_wins_then_the_companys_then_the_default():
    rows = [_row("count_gap", "Company first", position=0, action="ask_about_issue"),
            _row("count_gap", "Brighton only", site="BRI", position=0, action="wms_recount_task", line="Count it")]
    out = next_steps.steps_payload(rows)
    gaps = out["kinds"]["count_gap"]
    assert gaps["company"] == [{"title": "Company first", "line": None, "action": "ask_about_issue"}]
    assert gaps["sites"] == {"BRI": [{"title": "Brighton only", "line": "Count it", "action": "wms_recount_task"}]}
    # a kind with no list of its own gets the default, and no site lists
    shorts = out["kinds"]["chronic_short"]
    assert [s["title"] for s in shorts["company"]] == [s.title for s in next_steps.DEFAULTS["chronic_short"]]
    assert shorts["sites"] == {}
    assert set(out["kinds"]) == {spec.kind for spec in kinds.KINDS}
    assert out["actions"]["wms_recount_task"] == {"label": "Create a recount task", "is_connected": False}


def test_steps_keep_their_order():
    rows = [_row("empty_location", "Second", position=1, action="ask_about_issue"),
            _row("empty_location", "First", position=0, action="ask_about_issue")]
    assert [s["title"] for s in next_steps.steps_payload(rows)["kinds"]["empty_location"]["company"]] == ["First", "Second"]


async def test_another_companys_lists_never_reach_this_companys_row(db):
    db.add_all([_row("count_gap", "Ours", action="ask_about_issue"),
                IssueNextStep(customer_code=CC, company=OTHER, site_id=None, kind="count_gap", position=0,
                              title="Theirs", action="ask_about_issue")])
    await db.flush()
    rows = await next_steps.rows_of(db, CC, COMPANY)
    assert [r.title for r in rows] == ["Ours"]


async def test_a_list_is_replaced_whole_and_a_bad_one_is_refused(db):
    await next_steps.replace_list(db, CC, COMPANY, "BRI", "count_gap", [
        {"title": "Recount", "action": "wms_recount_task"}, {"title": "Adjust", "line": "After the count", "action": "wms_stock_adjustment"}],
        actor="test")
    await next_steps.replace_list(db, CC, COMPANY, "BRI", "count_gap", [{"title": "Only this", "action": "ask_about_issue"}], actor="test")
    rows = (await db.execute(select(IssueNextStep).where(IssueNextStep.customer_code == CC))).scalars().all()
    assert [(r.site_id, r.position, r.title, r.updated_by) for r in rows] == [("BRI", 0, "Only this", "test")]
    for bad in ([{"title": "x", "action": "launch_rocket"}], [{"title": "", "action": "ask_about_issue"}]):
        with pytest.raises(ValueError):
            await next_steps.replace_list(db, CC, COMPANY, None, "count_gap", bad, actor="test")
    with pytest.raises(ValueError):
        await next_steps.replace_list(db, CC, COMPANY, None, "nope", [{"title": "x", "action": "ask_about_issue"}], actor="test")
    with pytest.raises(ValueError):
        await next_steps.replace_list(db, CC, COMPANY, None, "count_gap",
                                      [{"title": f"s{i}", "action": "ask_about_issue"} for i in range(next_steps.MAX_STEPS + 1)], actor="test")


async def test_the_advisories_row_carries_the_next_steps():
    async with async_session() as db:
        db.add(_row("count_gap", "Brighton recount", site="BRI", action="wms_recount_task"))
        await db.commit()
        mirror = InMemoryMirrorWriter()
        await advisories_mirror.mirror_customer(db, mirror, CC, now=NOW)
        await db.execute(delete(IssueNextStep).where(IssueNextStep.customer_code == CC))
        await db.commit()
    payload = json.loads(mirror.items[(f"EYE#{CC}", "ADVISORIES")].payload_json)
    assert payload["next_steps"]["kinds"]["count_gap"]["sites"]["BRI"][0]["title"] == "Brighton recount"
    assert "ask_about_issue" in payload["next_steps"]["actions"]
