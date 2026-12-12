"""Chunk 285: a report command in a routine sent to a channel stays inside the channel's sites.

A routine runs a question as its owner. Sent to a group's channel, a question the model answers
has read inside the group's sites since chunk 247. A report command (`/brief`, `/review`,
`/logins`) is answered before the model, and that path took the owner's scope alone: an Admin's
`/brief` for all sites, sent to a Brighton channel, posted every site's figures there. From this
chunk the report is built inside both limits, the owner's permissions and the channel's sites,
and it is refused in one plain sentence where the two leave nothing it can honestly be about.

Pinned here
-----------
    site      which site a report is for, given what the scope covers and what was asked
    channel   an all-sites owner's /brief sent to a Brighton group is Brighton's brief, read in a
              session limited to Brighton
    owner     the owner's own permissions still decide first
    nothing   no common site, or a report that compares every site, is refused and never built
    wiring    a routine's group reaches the report path; a person's own question is unchanged
"""
import uuid

import pytest

from app import teams_question_steps
from app.services import scoped_data
from app.services.ask import briefs
from app.services.groups.store import GroupSites
from app.services.scoped_data import DataScope
from app.services.teams import routine_reports
from app.services.teams.contracts import QuestionJob
from tests.test_group_sites_chunk247 import CC, _customer, _make  # noqa: F401  (the fixture is autouse)

EVERY = DataScope(CC, all_sites=True, company="915")
BRIGHTON = DataScope(CC, site_ids=("BRI",), company="915")


# ==================================================== 1. which site a report is for

def test_a_report_is_for_the_site_asked_when_the_scope_covers_it():
    assert briefs.report_site(EVERY, "all") == ("all", None)
    assert briefs.report_site(EVERY, "BRI") == ("BRI", None)
    assert briefs.report_site(BRIGHTON, "BRI") == ("BRI", None)


def test_all_sites_asked_inside_one_site_is_that_sites_report():
    # the channel may see Brighton only, so "all sites" there can only honestly mean Brighton
    assert briefs.report_site(BRIGHTON, "all") == ("BRI", None)


def test_a_site_outside_the_scope_or_a_scope_of_several_sites_asked_for_all_is_refused():
    site, refusal = briefs.report_site(BRIGHTON, "LON")
    assert site is None and "LON" in refusal
    two = DataScope(CC, site_ids=("BIC", "BRI"), company="915")
    site, refusal = briefs.report_site(two, "all")
    assert site is None and "BIC, BRI" in refusal
    site, refusal = briefs.report_site(DataScope(CC, company="915"), "all")
    assert site is None and "no site" in refusal


# ==================================================== 2. through the consumer

def _job(sender: str, question: str, site_id: str = "all") -> QuestionJob:
    return QuestionJob(job_id=f"task-{uuid.uuid4()}", tenant_id="t", customer_code=CC, conversation_id="c",
                       sender_object_id=sender, sender_name=sender, question=question, source="tab",
                       site_id=site_id)


@pytest.fixture
def built(monkeypatch):
    """Record what the report builder was asked for, instead of building real reports."""
    calls = []

    async def compute(db, customer_code, site, *, now=None, **_):
        calls.append({"site": site.site_id if site else "all", "is_site_limited": scoped_data.is_site_limited(db),
                      "company": scoped_data.company_of(db)})
        report = {"id": "x", "title": "T", "headline": "fine", "tiles": [], "findings": [], "actions": [],
                  "placeholders": []}
        return {"available": True, "scope": site.name if site else "all sites",
                "reports": {rid: report for rid in ("health_check", "dispatch_readiness", "site_performance", "sign_ins")}}

    monkeypatch.setattr(routine_reports, "compute", compute)
    return calls


async def test_an_all_sites_owners_brief_sent_to_a_brighton_group_is_brightons(built):
    text, direct = await teams_question_steps.before_the_model(_job("u-ops", "/brief"), GroupSites(False, ("BRI",)))
    assert built == [{"site": "BRI", "is_site_limited": True, "company": "915"}]
    assert direct["answer"].startswith("Brighton brief:")
    # the same for the sign-ins report
    await teams_question_steps.before_the_model(_job("u-ops", "/logins"), GroupSites(False, ("BRI",)))
    assert built[-1] == {"site": "BRI", "is_site_limited": True, "company": "915"}


async def test_the_owners_own_question_is_answered_as_before(built):
    await teams_question_steps.before_the_model(_job("u-ops", "/brief"))
    assert built == [{"site": "all", "is_site_limited": False, "company": "915"}]
    await teams_question_steps.before_the_model(_job("u-bri", "/brief", "BRI"))
    assert built[-1] == {"site": "BRI", "is_site_limited": True, "company": "915"}


async def test_the_owners_permissions_still_decide_first(built):
    # Bea may see Brighton only: her /brief for London is refused whatever the group covers
    _, direct = await teams_question_steps.before_the_model(_job("u-bri", "/brief", "LON"), GroupSites(True, ()))
    # refused by her role's rule or, where that allows it, by her own data scope: never built
    assert built == [] and "LON" in direct["answer"] and direct["blocks"] == []


async def test_no_common_site_is_refused_and_nothing_is_built(built):
    # Bea (Brighton) sends to a London group: the owner and the channel share no site
    _, direct = await teams_question_steps.before_the_model(_job("u-bri", "/brief", "BRI"), GroupSites(False, ("LON",)))
    assert built == [] and direct["blocks"] == [] and "no site" in direct["answer"]


async def test_a_report_that_compares_every_site_is_not_posted_to_a_channel_of_some_sites(built):
    _, direct = await teams_question_steps.before_the_model(_job("u-ops", "/review"), GroupSites(False, ("BRI",)))
    assert built == [] and "every site" in direct["answer"]
    # sent to an all-sites group it is built as before
    await teams_question_steps.before_the_model(_job("u-ops", "/review"), GroupSites(True, ()))
    assert built == [{"site": "all", "is_site_limited": False, "company": "915"}]


async def test_a_routines_group_reaches_the_report_path(monkeypatch):
    stock = await _make("Stock", GroupSites(False, ("BRI",)), topics=("schedule",))
    seen = {}

    async def before(job, within=None):
        seen["within"] = within
        return job.question, {"answer": "ok", "blocks": []}

    async def allowed(job):
        return None

    monkeypatch.setattr(teams_question_steps, "before_the_model", before)
    monkeypatch.setattr(teams_question_steps, "check_access", allowed)

    class Task:
        id, customer_code, owner_object_id, owner_name = uuid.uuid4(), CC, "u-ops", "Olu"
        query_text, title, site_id = "/brief", "Morning brief", "all"
        target, target_group_id = "channel", uuid.UUID(stock)

    out = await teams_question_steps.run_task_query(Task())
    assert seen["within"] == GroupSites(False, ("BRI",)) and out["answer"] == "ok"
    Task.target, Task.target_group_id = "me", None
    await teams_question_steps.run_task_query(Task())
    assert seen["within"] is None
