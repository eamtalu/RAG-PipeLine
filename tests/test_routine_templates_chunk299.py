"""Chunk 299 (routines and watches by company, site and user, step 4): templates people adopt.

The ready reports of the routine library are fixed in code; an Admin could not offer a routine
of their own to everyone. From this chunk an Admin publishes a routine as a template, for the
company in use, for every site or for the sites named (owner's decision, 5 Dec 2026: Admins
publish, people adopt; nothing is managed centrally). A template is not a routine: publishing
makes no `teams_tasks` row, so nothing runs, and it carries no owner, no site of its publisher
and no destination. Adopting is the ordinary `task_create` naming the template: the routine it
makes is the person's own, in their own scope, shown to them. Made-up company numbers.

Pinned here
-----------
    publishing   only an Admin ; from one of their routines or from fields ; the question, the
                 time and the display are kept, the owner, the site and the destination are not ;
                 no routine is made ; a site the data space does not have is refused
    seeing       every site's template: anyone active ; a site's: someone with one of its sites ;
                 never another company's ; never a retired one
    adopting     makes the person's own routine in their own scope, to "me", marked with the
                 template ; refused when the template is not theirs to see, is retired, or is
                 not about the site it is adopted on
    retiring     only an Admin ; routines already made from it stay as they are
    the row      the company's live templates, each with the label of its scope
"""
import json
import uuid
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import delete, func, select, text

from app.config.database import async_session
from app.persistence.models.access import AuditEvent
from app.persistence.models.customer import Customer
from app.persistence.models.notification_group import NotificationGroup
from app.persistence.models.task import TeamsTask, TeamsTaskTemplate
from app.persistence.models.tenant_company import ENABLED, NOT_CONFIGURED, TenantCompany
from app.persistence.models.tenant_site import TenantSite
from app.services import access
from app.services.access.people import users
from app.services.tasks import commands, templates
from app.services.teams.command_outcome import Refused
from app.services.teams.contracts import Command, QuestionJob
from app.services.teams.mirror import InMemoryMirrorWriter
from tests.company_fixtures import enabled_company

CC = "test_c299"
TZ = ZoneInfo("Europe/London")
NOW = datetime(2026, 11, 30, 9, 0, tzinfo=timezone.utc)  # a Monday
SUPER = users.Actor.system("superadmin")
WEEKDAYS_7 = {"kind": "recurring", "weekdays": [0, 1, 2, 3, 4], "time": "07:00"}
ROUTINE = {"kind": "schedule", "title": "Short products", "query_text": "what is short today?",
           "when": WEEKDAYS_7, "show_as": "summary"}
NAMES = {"u-adm": "Ada Admin", "u-sam": "Sam Super", "u-lee": "Lee London"}


async def _wipe() -> None:
    async with async_session() as s:
        for model in (AuditEvent, TeamsTaskTemplate, TeamsTask):
            await s.execute(delete(model).where(model.customer_code == CC))
        await s.execute(delete(Customer).where(Customer.customer_code == CC))
        await s.commit()


@pytest.fixture(autouse=True)
async def _customer():
    """Company 701 with Alpha and Beta; an all-sites Admin, an Alpha and a Beta supervisor."""
    await _wipe()
    async with async_session() as s:
        s.add(Customer(customer_code=CC, display_name="C299", timezone="Europe/London"))
        await s.flush()
        s.add(enabled_company(CC, "701"))
        s.add_all([TenantSite(customer_code=CC, site_id="AAA", name="Alpha", sort_order=1),
                   TenantSite(customer_code=CC, site_id="BBB", name="Beta", sort_order=2)])
        await s.commit()
        for oid, role, sites in (("u-adm", "admin", ()), ("u-sam", "supervisor", ("AAA",)),
                                 ("u-lee", "supervisor", ("BBB",))):
            await users.create_user(s, CC, oid, actor=SUPER, now=NOW, change=users.UserChange(
                display_name=NAMES[oid], role_code=role, site_ids=sites or None, all_sites=not sites))
        await s.commit()
    yield
    await _wipe()


def _job(sender: str, kind: str, payload: dict, site: str | None = "AAA") -> QuestionJob:
    return QuestionJob(job_id=f"j-{uuid.uuid4()}", tenant_id="t", customer_code=CC,
                       conversation_id="c", sender_object_id=sender, sender_name=NAMES[sender],
                       question=f"tasks: {kind}", source="tab", site_id=site,
                       command=Command(kind=kind, by=sender, payload=payload))


async def _run(sender: str, kind: str, payload: dict, site: str | None = "AAA", mirror=None):
    return await commands.run(_job(sender, kind, payload, site), now=NOW,
                              mirror=mirror if mirror is not None else InMemoryMirrorWriter())


async def _templates() -> list[TeamsTaskTemplate]:
    async with async_session() as s:
        return list((await s.execute(select(TeamsTaskTemplate).where(
            TeamsTaskTemplate.customer_code == CC).order_by(TeamsTaskTemplate.created_at))).scalars())


async def _tasks(owner: str) -> list[TeamsTask]:
    async with async_session() as s:
        return list((await s.execute(select(TeamsTask).where(
            TeamsTask.customer_code == CC, TeamsTask.owner_object_id == owner))).scalars())


async def _publish(site_ids=None, **over) -> TeamsTaskTemplate:
    await _run("u-adm", "template_publish", {**ROUTINE, "site_ids": site_ids, **over}, site=None)
    return (await _templates())[-1]


async def _enable(company: str) -> None:
    async with async_session() as s:
        from sqlalchemy import update
        await s.execute(update(TenantCompany).where(TenantCompany.customer_code == CC).values(state=NOT_CONFIGURED))
        row = await s.scalar(select(TenantCompany).where(TenantCompany.customer_code == CC,
                                                         TenantCompany.company == company))
        if row is None:
            s.add(enabled_company(CC, company))
        else:
            row.state = ENABLED
        await s.commit()


# ==================================================== 1. publishing


async def test_the_database_holds_the_template_table(db):
    columns = {name for (name,) in (await db.execute(text(
        "select column_name from information_schema.columns where table_name = 'teams_task_templates'"))).all()}
    assert {"company", "site_ids", "fields", "published_by", "retired_at"} <= columns


async def test_an_admin_publishes_for_every_site_and_no_routine_is_made():
    outcome = await _run("u-adm", "template_publish", {**ROUTINE, "site_ids": None}, site=None)
    assert outcome.text == "published as a template for Company 701 · All sites · Short products"
    (made,) = await _templates()
    assert (made.company, made.site_ids, made.published_by, made.retired_at) == ("701", None, "u-adm", None)
    assert made.fields == {"kind": "schedule", "title": "Short products", "query_text": "what is short today?",
                           "when": WEEKDAYS_7, "note": None, "show_as": "summary"}
    # a template is never a scheduled job: nothing was added to anyone's routines
    async with async_session() as s:
        assert await s.scalar(select(func.count()).select_from(TeamsTask).where(TeamsTask.customer_code == CC)) == 0


async def test_publishing_for_chosen_sites_keeps_the_list_and_refuses_an_unknown_site():
    made = await _publish(["BBB", "AAA"])
    assert made.site_ids == ["AAA", "BBB"]
    with pytest.raises(Refused) as refused:
        await _run("u-adm", "template_publish", {**ROUTINE, "site_ids": ["ZZZ"]}, site=None)
    assert "ZZZ" in str(refused.value)
    assert len(await _templates()) == 1


async def test_publishing_from_a_routine_copies_what_it_asks_and_never_its_owner_site_or_destination():
    await _run("u-adm", "task_create", {**ROUTINE, "note": "before the vans"}, site="AAA")
    (task,) = await _tasks("u-adm")
    # even a routine that posts to a channel publishes without its destination
    async with async_session() as s:
        group = NotificationGroup(customer_code=CC, name="Stock", topics=["schedule"], company="701")
        s.add(group)
        await s.flush()
        row = await s.get(TeamsTask, task.id)
        row.target, row.target_group_id = "channel", group.id
        await s.commit()
    await _run("u-adm", "template_publish", {"task_id": str(task.id), "site_ids": None}, site=None)
    (made,) = await _templates()
    assert made.fields == {"kind": "schedule", "title": "Short products", "query_text": "what is short today?",
                           "when": WEEKDAYS_7, "note": "before the vans", "show_as": "summary"}
    assert not {"target", "target_group_id", "owner_object_id", "site_id", "site_ids", "company"} & set(made.fields)
    assert (made.company, made.site_ids) == ("701", None)


async def test_only_an_admin_publishes_and_only_their_own_routine():
    with pytest.raises(Refused) as refused:
        await _run("u-sam", "template_publish", {**ROUTINE, "site_ids": None})
    assert str(refused.value) == "only an Admin publishes a template"
    await _run("u-sam", "task_create", dict(ROUTINE), site="AAA")
    (sams,) = await _tasks("u-sam")
    with pytest.raises(Refused):
        await _run("u-adm", "template_publish", {"task_id": str(sams.id), "site_ids": None}, site=None)
    assert await _templates() == []


async def test_nothing_is_published_while_no_company_is_in_use():
    async with async_session() as s:
        await s.execute(delete(TenantCompany).where(TenantCompany.customer_code == CC))
        await s.commit()
    with pytest.raises(Refused) as refused:
        await _run("u-adm", "template_publish", {**ROUTINE, "site_ids": None}, site=None)
    assert "no company" in str(refused.value)


# ==================================================== 2. seeing


async def test_a_person_sees_the_templates_about_a_site_they_have_in_the_company_in_use():
    every = await _publish(None, title="Every site")
    alpha = await _publish(["AAA"], title="Alpha only")
    both = await _publish(["AAA", "BBB"], title="Both")
    async with async_session() as s:
        sam = await access.access_record_for(s, CC, "u-sam")
        lee = await access.access_record_for(s, CC, "u-lee")
        adm = await access.access_record_for(s, CC, "u-adm")
        see = lambda record: [t.fields["title"] for t in (every, alpha, both)  # noqa: E731
                              if templates.is_visible_to(t, record, company="701")]
        assert see(sam) == ["Every site", "Alpha only", "Both"]
        assert see(lee) == ["Every site", "Both"]
        assert see(adm) == ["Every site", "Alpha only", "Both"]
        # another company in use: none of 701's templates is offered
        assert not any(templates.is_visible_to(t, sam, company="702") for t in (every, alpha, both))


# ==================================================== 3. adopting


async def test_adopting_makes_the_persons_own_routine_in_their_own_scope():
    made = await _publish(None)
    outcome = await _run("u-lee", "task_create", {**ROUTINE, "when": {**WEEKDAYS_7, "time": "06:30"},
                                                 "template_id": str(made.id), "via": "template"}, site="BBB")
    assert outcome.text.startswith("added to your routines")
    (task,) = await _tasks("u-lee")
    assert (task.owner_object_id, task.company, task.site_ids, task.target, task.target_group_id) == (
        "u-lee", "701", ["BBB"], "me", None)
    assert (task.created_via, task.source, task.when["time"]) == ("template", {"template_id": str(made.id)}, "06:30")
    # the Admin who published it owns nothing because of it
    assert await _tasks("u-adm") == []


async def test_a_template_never_gives_its_adopter_a_destination():
    made = await _publish(None)
    await _run("u-sam", "task_create", {**ROUTINE, "template_id": str(made.id), "target": "channel",
                                        "target_group_id": str(uuid.uuid4())}, site="AAA")
    (task,) = await _tasks("u-sam")
    assert (task.target, task.target_group_id) == ("me", None)


async def test_adopting_is_refused_for_a_template_that_is_not_the_persons_to_use():
    alpha = await _publish(["AAA"])
    with pytest.raises(Refused) as refused:
        await _run("u-lee", "task_create", {**ROUTINE, "template_id": str(alpha.id)}, site="BBB")
    assert str(refused.value) == "this template is not for Beta"
    # the Admin has every site, but on Beta's view the Alpha template is still not Beta's
    with pytest.raises(Refused):
        await _run("u-adm", "task_create", {**ROUTINE, "template_id": str(alpha.id)}, site="BBB")
    with pytest.raises(Refused):
        await _run("u-sam", "task_create", {**ROUTINE, "template_id": str(uuid.uuid4())}, site="AAA")
    await _enable("702")
    with pytest.raises(Refused) as refused:
        await _run("u-sam", "task_create", {**ROUTINE, "template_id": str(alpha.id)}, site="AAA")
    assert "company 701" in str(refused.value)
    assert await _tasks("u-lee") == [] and await _tasks("u-sam") == []


# ==================================================== 4. retiring


async def test_an_admin_retires_a_template_and_routines_made_from_it_stay():
    made = await _publish(None)
    await _run("u-sam", "task_create", {**ROUTINE, "template_id": str(made.id)}, site="AAA")
    with pytest.raises(Refused):
        await _run("u-sam", "template_retire", {"template_id": str(made.id)})
    outcome = await _run("u-adm", "template_retire", {"template_id": str(made.id)}, site=None)
    assert outcome.text == "template retired · Short products"
    (row,) = await _templates()
    assert row.retired_at is not None
    with pytest.raises(Refused) as refused:
        await _run("u-lee", "task_create", {**ROUTINE, "template_id": str(made.id)}, site="BBB")
    assert str(refused.value) == "this template was retired"
    (kept,) = await _tasks("u-sam")
    assert kept.status == "active"


# ==================================================== 5. the row


async def test_the_row_lists_the_companys_live_templates_with_their_labels():
    await _publish(None, title="Every site")
    gone = await _publish(["AAA"], title="Gone")
    await _publish(["BBB", "AAA"], title="Both")
    writer = InMemoryMirrorWriter()
    await _run("u-adm", "template_retire", {"template_id": str(gone.id)}, site=None, mirror=writer)
    async with async_session() as s:
        payload = await templates.company_payload(s, CC, now=NOW)
    assert payload["company"] == "701"
    assert [(t["title"], t["site_ids"], t["scope_label"], t["when_text"] is not None) for t in payload["templates"]] == [
        ("Both", ["AAA", "BBB"], "Company 701 · All sites", True),
        ("Every site", None, "Company 701 · All sites", True)]
    assert all(t["published_by_name"] == "Ada Admin" for t in payload["templates"])
    # the command wrote the row for the edge, under the company's key and the plain one
    keys = {sk for (_pk, sk), env in writer.items.items() if env.row_type == "routine_templates"}
    assert keys == {"CO#701#ROUTINE_TEMPLATES", "ROUTINE_TEMPLATES"}
    await _enable("702")
    async with async_session() as s:
        assert (await templates.company_payload(s, CC, now=NOW))["templates"] == []


async def test_the_sweep_rewrites_the_row_so_a_change_of_company_empties_it():
    from app.services.tasks import mirror as tasks_mirror
    await _publish(None)
    writer = InMemoryMirrorWriter()
    await tasks_mirror.sweep_once(writer, only=[CC], now=NOW)
    row = json.loads(writer.items[("EYE#" + CC, "CO#701#ROUTINE_TEMPLATES")].payload_json)
    assert [t["title"] for t in row["templates"]] == ["Short products"]
    await _enable("702")
    await tasks_mirror.sweep_once(writer, only=[CC], now=NOW)
    assert json.loads(writer.items[("EYE#" + CC, "CO#702#ROUTINE_TEMPLATES")].payload_json)["templates"] == []
