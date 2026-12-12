"""Chunk 317: Ask reads only the site selected in the context bar, in Live and in Test.

Owner, 7 Dec 2026: "Ask reads only the selected site. On All sites it covers every site you may
see." The base scope a person's record gives (Live, or the test company in Test) is cut down by
narrowing rules applied in order; the selected site is one rule, a group's sites another.
Made-up spaces, companies and sites.

Pinned here
-----------
    Live      an Admin on BRI reads BRI only; on All sites every site; a Supervisor of BRI on LON,
              or anyone on a site that does not exist, reads nothing and is told why
    Test      a Supervisor of BRI and LON on BRI reads 940/BRI only; on All sites their test sites;
              on a live site the test space has not, nothing
    unchanged a group post keeps the group narrowing; a routine run is not narrowed by its site
    rules     applied in order; a closed scope stays closed and later rules are not asked
"""

import uuid
from datetime import datetime, timezone

import pytest
from sqlalchemy import delete

from app.config.database import async_session
from app.persistence.models.access import AuditEvent
from app.persistence.models.customer import Customer, LogSpaceEnvironment, LogSpaceKind
from app.persistence.models.teams_test_mode import TeamsTestMode
from app.persistence.models.tenant_company import ENABLED, TenantCompany
from app.persistence.repositories.site_repository import SiteRepository
from app.services import scoped_data
from app.services.access.people import users
from app.services.groups.store import GroupSites
from app.services.teams.contracts import Command, QuestionJob
from app.services.teams.mirror import InMemoryMirrorWriter
from app.services.test_mode import commands as test_commands
from app.services.test_mode import store as test_store

LIVE, TEST = "test_c317_live", "test_c317_test"
NOW = datetime.now(timezone.utc).replace(microsecond=0)
SITES = ("BRI", "LON", "BIC", "ZZZ")


async def _wipe() -> None:
    async with async_session() as s:
        for model in (TeamsTestMode, TenantCompany, AuditEvent):
            await s.execute(delete(model).where(model.customer_code.in_((LIVE, TEST))))
        for space in (LIVE, TEST):
            for site in SITES:
                await SiteRepository(s).remove(space, site)
        await s.execute(delete(Customer).where(Customer.customer_code == TEST))
        await s.execute(delete(Customer).where(Customer.customer_code == LIVE))
        await s.commit()


@pytest.fixture(autouse=True)
async def spaces():
    """A live space (company 701; BRI = 701/BRI, LON = 701/LON, BIC = 720/BIC only) and its test
    space (company 940; BRI = 940/BRI, LON = 940/LON); an Admin, a Supervisor of BRI, and a
    Supervisor of BRI, LON and BIC."""
    await _wipe()
    async with async_session() as db:
        db.add(Customer(customer_code=LIVE, display_name="Live Co", kind=LogSpaceKind.permanent,
                        environment=LogSpaceEnvironment.live))
        await db.flush()
        db.add(Customer(customer_code=TEST, display_name="Test Co", kind=LogSpaceKind.permanent,
                        environment=LogSpaceEnvironment.test, test_of=LIVE))
        await db.flush()
        for space, company in ((LIVE, "701"), (TEST, "940")):
            db.add(TenantCompany(customer_code=space, company=company, state=ENABLED, first_seen_at=NOW,
                                 last_seen_at=NOW))
        repo = SiteRepository(db)
        for order, (site, company) in enumerate((("BRI", "701"), ("LON", "701"), ("BIC", "720"))):
            await repo.upsert(LIVE, site, site, sort_order=order)
            await repo.set_places(LIVE, site, [(company, site)], actor="test")
        for order, site in enumerate(("BRI", "LON")):
            await repo.upsert(TEST, site, f"{site} test", sort_order=order)
            await repo.set_places(TEST, site, [("940", site)], actor="test")
        await users.create_user(
            db, LIVE, "u-adm", actor=users.Actor.system("superadmin"), now=NOW,
            change=users.UserChange(display_name="u-adm", role_code="admin", all_sites=True))
        for object_id, sites in (("u-sup", ("BRI",)), ("u-sup-three", ("BRI", "LON", "BIC"))):
            await users.create_user(
                db, LIVE, object_id, actor=users.Actor.system("superadmin"), now=NOW,
                change=users.UserChange(display_name=object_id, role_code="supervisor", all_sites=False,
                                        site_ids=sites))
        await db.commit()
    yield
    await _wipe()


def _question(sender: str, site_id: str | None, job_id: str | None = None) -> QuestionJob:
    return QuestionJob(job_id=job_id or f"j-{uuid.uuid4()}", tenant_id="t", customer_code=LIVE,
                       conversation_id="c", sender_object_id=sender, sender_name=sender,
                       question="how many picks are open?", source="tab", site_id=site_id)


async def _switch_to_test(sender: str) -> None:
    job = QuestionJob(job_id=f"j-{uuid.uuid4()}", tenant_id="t", customer_code=LIVE, conversation_id="c",
                      sender_object_id=sender, sender_name=sender, question="admin: test_mode_set",
                      source="tab", command=Command(kind="test_mode_set", by=sender, payload={"company": "940"}))
    outcome = await test_commands.run(job, mirror=InMemoryMirrorWriter())
    for follow_up in outcome.after_answer:
        await follow_up()


async def _scope(job: QuestionJob, within=None) -> scoped_data.DataScope:
    from app import teams_question_steps

    return (await teams_question_steps.asker(job, within))[1]


def _pairs(scope: scoped_data.DataScope) -> list[tuple[str | None, str]]:
    return [(place.company, place.warehouse) for place in scope.site_places]


# ==================================================== 1. Live


async def test_an_admin_on_brighton_reads_brighton_only():
    scope = await _scope(_question("u-adm", "BRI"))
    assert (scope.customer_code, scope.all_sites, scope.site_ids, scope.closed_reason) == (LIVE, False, ("BRI",), "")
    assert _pairs(scope) == [("701", "BRI")]
    assert scope.selected_site == "BRI"
    assert "about BRI, the site selected" in scope.note


@pytest.mark.parametrize("site_id", ["all", None])
async def test_an_admin_on_all_sites_reads_every_site(site_id):
    scope = await _scope(_question("u-adm", site_id))
    assert (scope.customer_code, scope.all_sites, scope.company, scope.closed_reason) == (LIVE, True, "701", "")
    assert scope.selected_site is None


async def test_a_supervisor_of_two_sites_on_one_reads_that_one():
    scope = await _scope(_question("u-sup-three", "LON"))
    assert (scope.site_ids, _pairs(scope), scope.closed_reason) == (("LON",), [("701", "LON")], "")


async def test_a_supervisor_of_brighton_on_london_reads_nothing():
    scope = await _scope(_question("u-sup", "LON"))
    assert (scope.all_sites, scope.site_ids, scope.places) == (False, (), ())
    assert scope.closed_reason == scoped_data.OUTSIDE_YOUR_SITES
    assert scope.is_closed and "No data can be read" in scope.note


@pytest.mark.parametrize("site_id", [
    "ZZZ",   # no such site in the space
    "BIC",   # a site that stands only for company 720, while the space reads 701
])
async def test_an_admin_on_a_site_outside_the_space_reads_nothing(site_id):
    scope = await _scope(_question("u-adm", site_id))
    assert (scope.all_sites, scope.site_ids, scope.closed_reason) == (False, (), scoped_data.OUTSIDE_YOUR_SITES)


async def test_the_trace_keeps_the_narrowed_scope():
    from app import teams_question_steps

    job = _question("u-adm", "BRI")
    record, scope = await teams_question_steps.asker(job)
    facts = teams_question_steps.access_facts(record, scope, job)
    assert (facts["all_sites"], facts["site_ids"], facts["closed_reason"]) == (False, ["BRI"], "")


# ==================================================== 2. Test


async def test_a_supervisor_in_test_on_brighton_reads_the_test_companys_brighton_only():
    await _switch_to_test("u-sup-three")
    scope = await _scope(_question("u-sup-three", "BRI"))
    assert (scope.customer_code, scope.company, scope.site_ids, scope.closed_reason) == (TEST, "940", ("BRI",), "")
    assert _pairs(scope) == [("940", "BRI")]


async def test_a_supervisor_in_test_on_all_sites_reads_their_test_sites():
    await _switch_to_test("u-sup-three")
    scope = await _scope(_question("u-sup-three", "all"))
    assert (scope.customer_code, scope.all_sites, scope.site_ids) == (TEST, False, ("BRI", "LON"))
    assert _pairs(scope) == [("940", "BRI"), ("940", "LON")]


async def test_a_supervisor_in_test_on_a_site_the_test_company_has_not_reads_nothing():
    await _switch_to_test("u-sup-three")
    scope = await _scope(_question("u-sup-three", "BIC"))
    assert (scope.customer_code, scope.site_ids, scope.closed_reason) == (TEST, (), test_store.SITE_NOT_IN_COMPANY)


async def test_an_admin_in_test_on_london_reads_the_test_companys_london_only():
    await _switch_to_test("u-adm")
    scope = await _scope(_question("u-adm", "LON"))
    assert (scope.customer_code, scope.all_sites, _pairs(scope)) == (TEST, False, [("940", "LON")])


# ==================================================== 3. what keeps its own scope


async def test_a_group_post_still_reads_inside_the_group():
    routine = _question("u-adm", None, job_id="task-7-1764072000")
    scope = await _scope(routine, within=GroupSites.of(False, ["LON"]))
    assert (scope.all_sites, scope.site_ids, _pairs(scope)) == (False, ("LON",), [("701", "LON")])


async def test_a_routine_run_is_not_narrowed_by_its_site():
    # chunk 312: Run now already freezes the view site into `within`; the job's site is a label
    routine = _question("u-adm", "BRI", job_id="task-7-1764072000")
    scope = await _scope(routine)
    assert (scope.all_sites, scope.selected_site) == (True, None)


# ==================================================== 4. the rules in order


class _Recording:
    """A rule that writes its name down and keeps or closes the scope."""

    def __init__(self, name: str, calls: list[str], close: bool = False) -> None:
        self.name, self.calls, self.close = name, calls, close

    async def narrow(self, db, scope):
        self.calls.append(self.name)
        if self.close:
            return scoped_data.DataScope(scope.customer_code, closed_reason=f"closed by {self.name}")
        return scope


async def test_rules_run_in_the_order_given():
    calls: list[str] = []
    rules = [_Recording("group", calls), _Recording("site", calls)]
    scope = await scoped_data.apply_narrowings(None, scoped_data.DataScope("c", all_sites=True), rules)
    assert calls == ["group", "site"] and scope.all_sites


async def test_a_closed_scope_stays_closed_and_later_rules_are_not_asked():
    calls: list[str] = []
    rules = [_Recording("group", calls, close=True), _Recording("site", calls)]
    scope = await scoped_data.apply_narrowings(None, scoped_data.DataScope("c", all_sites=True), rules)
    assert calls == ["group"] and scope.closed_reason == "closed by group"


async def test_a_scope_closed_before_any_rule_keeps_its_first_reason():
    calls: list[str] = []
    closed = scoped_data.DataScope("c", closed_reason="no company is enabled")
    assert await scoped_data.apply_narrowings(None, closed, [_Recording("site", calls)]) is closed
    assert calls == []


async def test_no_rules_leave_the_scope_as_it_is():
    scope = scoped_data.DataScope("c", site_ids=("BRI",))
    assert await scoped_data.apply_narrowings(None, scope, []) is scope


@pytest.mark.parametrize("site_id", [None, "all"])
async def test_the_selected_site_rule_leaves_all_sites_alone(site_id):
    scope = scoped_data.DataScope("c", site_ids=("BRI", "LON"))
    assert await scoped_data.SelectedSiteNarrowing(site_id).narrow(None, scope) is scope


async def test_the_selected_site_rule_closes_on_a_site_outside_named_sites():
    rule = scoped_data.SelectedSiteNarrowing("LON", outside_reason="not yours")
    scope = await rule.narrow(None, scoped_data.DataScope("c", site_ids=("BRI",)))
    assert (scope.site_ids, scope.closed_reason) == ((), "not yours")
