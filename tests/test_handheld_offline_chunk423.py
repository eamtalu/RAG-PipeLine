"""Chunk 423: handheld offline, one builder for the Scanners page rules (owner, 23 Dec 2026,
Q4 a; device-health rule Q1 c, Q2 a).

- A scanner is cut off during a run of calls the WMS never answered, inside one app run: time
  the scanner was switched off or logged out between runs never counts.
- A gap during a site-wide outage (three or more scanners cut off at once) is not the scanner's
  own: it is reported as an outage and counts toward no scanner's check.
- "Check handheld H07" is due when its own local cut-off time in the window reaches 60 minutes,
  or it has 3 or more local gaps.
- A data space with no handheld telemetry has no figure: "no handheld telemetry yet".
"""

from datetime import datetime, timedelta, timezone

from app.services.report_builders import handheld_offline as ho
from app.services.report_builders.scanner_timeline import Event, build

START = datetime(2026, 12, 21, 0, 0, tzinfo=timezone.utc)
END = START + timedelta(days=7)


def _at(minutes: float) -> datetime:
    return START + timedelta(minutes=minutes)


def _call(device, minutes, *, cut=False, session=None):
    return Event(device=device, session=session or f"{device}-s1", at=_at(minutes),
                 user="PICKER1", warehouse="BRI", is_call=True, is_cut=cut)


def _report(events):
    return ho.report_of(build(events, start=START, end=END), site_id="BRI", start=START,
                        end=END, has_data=True, is_complete=True)


def _device(report, name):
    return next(d for d in report.devices if d.device == name)


# ---- the timeline: logged-out time never counts ----

def test_unanswered_calls_in_two_app_runs_are_two_gaps_not_one_overnight_gap():
    # H07's last calls of Monday's run went unanswered, then it was switched off; the first
    # calls of Tuesday's run went unanswered too. The night it was off is not a cut-off.
    page = build([_call("H07", 600, cut=True, session="H07-mon"),
                  _call("H07", 610, cut=True, session="H07-mon"),
                  _call("H07", 1980, cut=True, session="H07-tue"),
                  _call("H07", 1990, session="H07-tue")], start=START, end=END)
    cuts = page["scanners"][0]["cuts"]
    assert [(c["from"], c["to"]) for c in cuts] == [
        (_at(600).isoformat(), _at(610).isoformat()), (_at(1980).isoformat(), _at(1980).isoformat())]
    assert [c["is_recovered"] for c in cuts] == [False, True]


# ---- the builder: local gaps, site-wide outages, the device-health rule ----

def test_a_scanner_alone_cut_off_counts_its_own_minutes_and_gaps():
    report = _report([_call("H07", 0), _call("H07", 10, cut=True), _call("H07", 38, cut=True),
                      _call("H07", 40), _call("H02", 20)])
    h07 = _device(report, "H07")
    assert (h07.local_minutes, h07.local_gaps, h07.longest_minutes) == (28, 1, 28)
    assert not h07.needs_check and report.outages == ()
    assert report.to_record()["offline_minutes"] == 28


def test_sixty_minutes_of_local_cut_off_time_makes_a_check_due():
    report = _report([_call("H07", 0, cut=True), _call("H07", 35, cut=True), _call("H07", 36),
                      _call("H07", 100, cut=True), _call("H07", 125, cut=True), _call("H07", 126)])
    h07 = _device(report, "H07")
    assert (h07.local_minutes, h07.local_gaps) == (60, 2) and h07.needs_check
    assert report.to_record()["needs_check"] == ["H07"]


def test_three_short_local_gaps_make_a_check_due():
    report = _report([_call("H07", 0, cut=True), _call("H07", 1),
                      _call("H07", 50, cut=True), _call("H07", 51),
                      _call("H07", 90, cut=True), _call("H07", 92, cut=True), _call("H07", 93)])
    h07 = _device(report, "H07")
    assert (h07.local_minutes, h07.local_gaps) == (2, 3) and h07.needs_check


def test_a_site_wide_outage_is_reported_once_and_counts_toward_no_scanner():
    # 14:05 to 14:15: H02, H05 and H07 all lose the WMS together
    report = _report([_call(d, m, cut=True) for d in ("H02", "H05", "H07") for m in (845, 855)]
                     + [_call(d, 856) for d in ("H02", "H05", "H07")])
    assert all(d.local_minutes == 0 and d.local_gaps == 0 and not d.needs_check
               for d in report.devices)
    (outage,) = report.outages
    assert (outage.start, outage.end, outage.minutes, outage.devices) == (
        _at(845), _at(855), 10, ("H02", "H05", "H07"))
    record = report.to_record()
    assert record["site_wide_outages"] == 1 and record["offline_minutes"] == 0


def test_a_gap_that_only_partly_overlaps_an_outage_keeps_its_own_part():
    # 14:00 H07 alone, 14:05-14:10 all three, 14:10-14:15 H02 and H05: the outage is the five
    # minutes all three were down; the rest of each gap is the scanner's own
    report = _report([_call("H02", 845, cut=True), _call("H02", 855, cut=True), _call("H02", 856),
                      _call("H05", 845, cut=True), _call("H05", 855, cut=True), _call("H05", 856),
                      _call("H07", 840, cut=True), _call("H07", 850, cut=True), _call("H07", 851)])
    (outage,) = report.outages
    assert (outage.start, outage.end) == (_at(845), _at(850))
    assert [(d.device, d.local_minutes, d.local_gaps) for d in sorted(report.devices, key=lambda d: d.device)] == [
        ("H02", 5, 1), ("H05", 5, 1), ("H07", 5, 1)]


def test_no_telemetry_has_no_figure_rather_than_zero():
    report = ho.report_of(build([], start=START, end=END), site_id="LON", start=START, end=END,
                          has_data=False, is_complete=True)
    record = report.to_record()
    assert record["has_data"] is False
    assert record["offline_minutes"] is None and record["site_wide_outages"] is None


# ---- the weekly review's Handhelds section and its task rule ----

def _figure(metric, value, *, devices=(), outages=(), has_data=True, site="BRI"):
    evidence = {"has_data": has_data, "is_complete": True, "devices_cut_off": len(devices),
                "needs_check": [d["device"] for d in devices if d["needs_check"]],
                "devices": list(devices), "outages": list(outages)}
    return {"value": value, "definition": {"key": metric, "version": 1},
            "metric": {"key": metric, "name": metric, "version": 1, "unit": "minutes"},
            "site": site, "window": {"from": "2026-12-21", "to": "2026-12-27",
                                     "timezone": "Europe/London"},
            "source": {"key": "s", "mapping_version": 1},
            "provenance": {"source": "s", "mapping_version": 1},
            "is_complete": True, "evidence": evidence}


H07 = {"device": "H07", "site": "BRI", "local_minutes": 95, "local_gaps": 4,
       "longest_minutes": 40, "needs_check": True}
H02 = {"device": "H02", "site": "BRI", "local_minutes": 20, "local_gaps": 1,
       "longest_minutes": 20, "needs_check": False}
TUESDAY = {"from": "2026-12-22T14:05:00+00:00", "to": "2026-12-22T14:15:00+00:00",
           "minutes": 10, "devices": ["H02", "H05", "H07"]}


class _Reader:
    def __init__(self, **by_metric):
        self.by_metric = by_metric

    async def read(self, week, metric):
        return self.by_metric[metric]


def _week():
    from app.agent.workflows.weekly_review.contracts import Week

    return Week(customer_code="hh423", site="BRI", start="2026-12-21", end="2026-12-27")


async def test_the_handhelds_section_states_the_figures_and_one_observation_per_due_check():
    from app.agent.workflows.weekly_review import workers

    reader = _Reader(
        handhelds_offline_minutes=_figure("handhelds_offline_minutes", 115, devices=[H07, H02],
                                          outages=[TUESDAY]),
        handhelds_site_wide_outages=_figure("handhelds_site_wide_outages", 1, devices=[H07, H02],
                                            outages=[TUESDAY]))
    section = await workers.handhelds_section(_week(), reader)
    assert section.status == "ok"
    figures = [f for f in section.facts if f.kind == "figure"]
    observations = [f for f in section.facts if f.kind == "observation"]
    assert [f.value for f in figures] == [115, 1]
    # only H07 is due a check: H02's 20 minutes in one gap is below both limits
    assert [(o.entity, o.value, o.metric) for o in observations] == [("H07", 95, "handheld_check_due")]
    assert "1 site-wide outage: Tue 22 Dec 14:05, 10 min, 3 scanners" in section.reason


async def test_a_site_with_no_telemetry_says_so_and_proposes_nothing():
    from app.agent.workflows.weekly_review import workers

    reader = _Reader(
        handhelds_offline_minutes=_figure("handhelds_offline_minutes", None, has_data=False),
        handhelds_site_wide_outages=_figure("handhelds_site_wide_outages", None, has_data=False))
    section = await workers.handhelds_section(_week(), reader)
    assert section.status == "empty" and "no handheld telemetry yet" in section.reason
    assert not [f for f in section.facts if f.kind == "observation"]


def _brief(*facts, relations=()):
    from app.agent.workflows.weekly_review.contracts import Brief, StepResult

    return Brief(text="", sections=(StepResult("handhelds", "ok", "", facts=tuple(facts)),),
                 relations=tuple(relations))


def _observation(fact_id, entity, metric="handheld_check_due"):
    from app.agent.workflows.weekly_review.contracts import Fact

    return Fact(id=fact_id, kind="observation", metric=metric, metric_version=1, site="BRI",
                start="2026-12-21T00:00:00+00:00", end="2026-12-28T00:00:00+00:00", value=95,
                unit="minutes", evidence_id="e", source="s", mapping_version=1, adapter=None,
                adapter_version=None, fresh_at=None, read_at=None, entity=entity)


def test_a_due_check_proposes_check_handheld_on_its_own():
    from app.agent.workflows.weekly_review import actions

    (idea,) = actions.task_ideas(_brief(_observation("handhelds-101", "H07")))
    assert (idea.title, idea.device, idea.fact_ids) == ("Check handheld H07", "H07", ("handhelds-101",))


def test_a_late_route_beside_an_outage_proposes_nothing():
    # the step L rule is gone: H07 offline while route 14 left late is no reason for a task
    from app.agent.workflows.weekly_review import actions
    from app.agent.workflows.weekly_review.contracts import Relation

    late = _observation("deliveries-101", "14", metric="late_departure")
    offline = _observation("handhelds-102", "H07", metric="handheld_offline")
    relation = Relation(kind="correlation", fact_ids=("deliveries-101", "handhelds-102"),
                        overlap_start="2026-12-22T14:10:00+00:00",
                        overlap_end="2026-12-22T16:00:00+00:00")
    assert actions.task_ideas(_brief(late, offline, relations=[relation])) == ()


# ---- Ask ----

def test_ask_says_no_handheld_telemetry_yet_rather_than_zero():
    import json

    from app.agent.runtime.governed import _result

    result = _figure("handhelds_offline_minutes", None, has_data=False)
    result["metric"]["name"] = "Handheld offline minutes"
    served, line = _result({"result": json.dumps(result)})
    assert served and "no handheld telemetry yet" in line


# ---- the governed path end to end: telemetry, the dictionary, the adapter ----

import hashlib  # noqa: E402
import uuid  # noqa: E402

import pytest  # noqa: E402

from app.config.database import async_session  # noqa: E402

CC = "handheld423"
OWNER = "owner-423"
NOW = datetime(2026, 12, 22, 17, 0, tzinfo=timezone.utc)
MINUTES, OUTAGES = "handhelds_offline_minutes_t423", "handhelds_site_wide_outages_t423"


def _line(device, session, seq, minutes, *, failure=None, status=200, warehouse="BRI"):
    from app.persistence.models.handheld_telemetry import HandheldEvent

    at = START + timedelta(minutes=minutes)
    return HandheldEvent(
        id=uuid.uuid4(), customer_code=CC, session_id=session, seq=seq,
        line_hash=hashlib.sha256(f"{session}{seq}".encode()).hexdigest(), device_at=at,
        event="net.call", event_raw="net.call", device_name=device, user_name="PICKER1",
        warehouse=warehouse, failure=failure, status=status, attrs={}, ingested_at=at)


@pytest.fixture
async def published():
    """The two handheld figures published under test-only keys and mapped to the handheld
    builder for the tenant, which has Brighton."""
    from sqlalchemy import delete, select

    from app.persistence.models.business_dictionary import (
        DictionaryMapping,
        DictionaryMetric,
        DictionaryRoleGrant,
        DictionarySource,
        DictionaryTerm,
    )
    from app.persistence.models.customer import Customer
    from app.persistence.models.handheld_telemetry import HandheldEvent, HandheldSession
    from app.persistence.repositories.site_repository import SiteRepository
    from app.services.business_dictionary import mappings
    from app.services.business_dictionary import metrics as dictionary
    from app.services.business_dictionary.mappings import MappingDraft
    from app.services.business_dictionary.metrics import MetricDraft
    from app.services.business_dictionary.seed import SEED

    async def wipe():
        async with async_session() as db:
            await db.execute(delete(HandheldEvent).where(HandheldEvent.customer_code == CC))
            await db.execute(delete(HandheldSession).where(HandheldSession.customer_code == CC))
            await db.execute(delete(DictionaryMapping).where(DictionaryMapping.customer_code == CC))
            await db.execute(delete(DictionarySource).where(DictionarySource.source_key == "hh_423"))
            keys = [MINUTES, OUTAGES]
            await db.execute(delete(DictionaryTerm).where(DictionaryTerm.metric_key.in_(keys)))
            await db.execute(delete(DictionaryMetric).where(DictionaryMetric.metric_key.in_(keys)))
            await db.execute(delete(DictionaryRoleGrant).where(DictionaryRoleGrant.principal == OWNER))
            await db.execute(delete(Customer).where(Customer.customer_code == CC))
            await db.commit()

    await wipe()
    async with async_session() as db:
        db.add(Customer(customer_code=CC, name="handheld probe", timezone="Europe/London"))
        await db.flush()
        await SiteRepository(db).upsert(CC, "BRI", "Brighton")
        await db.commit()
        assert (await db.execute(select(Customer.id).where(Customer.customer_code == CC))).first()
    await dictionary.grant_publisher(OWNER, scope="*", granted_by="server operator", now=NOW)
    await mappings.add_source("hh_423", kind="builder", adapter="report_builder:handheld_offline",
                              description="handheld telemetry", by=OWNER, now=NOW)
    for draft in SEED:
        if draft.key not in ("handhelds_offline_minutes", "handhelds_site_wide_outages"):
            continue
        draft = MetricDraft(**{**draft.__dict__, "key": f"{draft.key}_t423",
                               "name": f"{draft.name} 423",
                               "aliases": tuple(f"{a} 423" for a in draft.aliases)})
        number = await dictionary.create_draft(draft, by=OWNER, now=NOW)
        await dictionary.approve(draft.key, number, by=OWNER, now=NOW)
        await dictionary.publish(draft.key, number, by=OWNER, now=NOW)
        version = await mappings.create_draft(MappingDraft(
            metric_key=draft.key, source_key="hh_423", customer_code=CC, precedence=1),
            by=OWNER, now=NOW)
        await mappings.approve(CC, draft.key, "hh_423", version, by=OWNER, now=NOW)
        await mappings.publish(CC, draft.key, "hh_423", version, by=OWNER, now=NOW)
    yield
    await wipe()


async def _ask(metric, *, scope=None):
    import json

    from app.services.analytics_agent import metric_tools
    from app.services.scoped_data import DataScope

    scope = scope or DataScope(CC, site_ids=("BRI",), selected_site="BRI")
    return json.loads(await metric_tools.run_metric_tool(
        scope, {"metric": metric, "site": "BRI", "start": "2026-12-21", "end": "2026-12-21"}))


async def test_the_metrics_tool_serves_the_scanners_own_minutes_from_the_builder(published):
    async with async_session() as db:
        db.add_all([_line("H07", "H07-s1", 1, 600), _line("H07", "H07-s1", 2, 610, failure="timeout", status=None),
                    _line("H07", "H07-s1", 3, 638, failure="timeout", status=None),
                    _line("H07", "H07-s1", 4, 640)])
        await db.commit()
    minutes = await _ask(MINUTES)
    assert minutes["value"] == 28, (minutes["evidence"]["devices"], minutes["evidence"]["outages"])
    assert minutes["provenance"]["adapter"] == "report_builder:handheld_offline"
    assert minutes["evidence"]["devices"][0]["device"] == "H07"
    assert (await _ask(OUTAGES))["value"] == 0


async def test_a_site_reader_sees_its_sites_telemetry_from_every_company(published):
    # owner 23 Dec 2026: whoever may see Brighton reads Brighton's scanners; a scanner moves
    # between companies but stays at its site, so no company limits the rows
    from sqlalchemy import select

    from app.persistence.models.handheld_telemetry import HandheldEvent, HandheldSession
    from app.services import scoped_data
    from app.services.scoped_data import DataScope

    async with async_session() as db:
        db.add_all([_line("H07", "H07-s1", 1, 600, warehouse="BRI"),
                    _line("H07", "H07-s1", 2, 590, warehouse=None),   # before sign-in
                    _line("L01", "L01-s1", 1, 600, warehouse="LON")])
        db.add(HandheldSession(customer_code=CC, session_id="H07-s1", device_name="H07",
                               warehouse="BRI", first_event_at=NOW, last_event_at=NOW,
                               event_count=2, updated_at=NOW))
        await db.commit()
    brighton = DataScope(CC, site_ids=("BRI",), selected_site="BRI", company="915")
    async with scoped_data.open_session(async_session, brighton) as db:
        seen = sorted((r.device_name, r.warehouse or "-") for r in (await db.execute(
            select(HandheldEvent).where(HandheldEvent.customer_code == CC))).scalars())
    assert seen == [("H07", "-"), ("H07", "BRI")]


async def test_a_data_space_with_no_telemetry_is_served_as_no_figure(published):
    minutes = await _ask(MINUTES)
    assert "value" in minutes, minutes
    assert minutes["value"] is None and minutes["evidence"]["has_data"] is False


# ---- review 1 of chunk 423 ----

def _user_call(device, minutes, user, *, cut=False, warehouse="BRI"):
    return Event(device=device, session=f"{device}-s1", at=_at(minutes), user=user,
                 warehouse=warehouse, is_call=True, is_cut=cut)


def test_r1_a_sign_out_or_another_person_ends_a_gap():
    sign_out = Event(device="H07", session="H07-s1", at=_at(720), user=None, warehouse="BRI",
                     is_call=False, is_cut=False)
    page = build([_user_call("H07", 719, "PICKER1", cut=True), sign_out,
                  _user_call("H07", 785, "PICKER2", cut=True), _user_call("H07", 786, "PICKER2")],
                 start=START, end=END)
    cuts = page["scanners"][0]["cuts"]
    # 11:59 and 13:05 are two gaps of one call each, not one gap of 66 minutes
    assert [(c["from"], c["to"]) for c in cuts] == [
        (_at(719).isoformat(), _at(719).isoformat()), (_at(785).isoformat(), _at(785).isoformat())]


def test_r1_site_wide_time_is_only_while_three_were_down_together():
    report = _report([_call("A", 540, cut=True), _call("A", 600, cut=True), _call("A", 601),
                      _call("B", 590, cut=True), _call("B", 610, cut=True), _call("B", 611),
                      _call("C", 595, cut=True), _call("C", 605, cut=True), _call("C", 606)])
    (outage,) = report.outages
    assert (outage.start, outage.end, outage.minutes) == (_at(595), _at(600), 5)
    # A keeps its own 55 minutes outside the outage; B and C keep theirs too
    assert (_device(report, "A").local_minutes, _device(report, "A").local_gaps) == (55, 1)
    assert _device(report, "B").local_minutes == 15 and _device(report, "C").local_minutes == 5


def test_r1_three_scanners_at_three_sites_are_no_outage():
    report = _report([Event(device=d, session=f"{d}-s1", at=_at(m), user="P", warehouse=w,
                            is_call=True, is_cut=m < 860)
                      for d, w in (("A", "BRI"), ("B", "LON"), ("C", "BIC"))
                      for m in (845, 855, 860)])
    assert report.outages == () and all(d.local_gaps == 1 for d in report.devices)


def test_r1_a_check_needs_a_full_sixty_minutes_not_a_rounded_one():
    report = _report([_call("H07", 0, cut=True), _call("H07", 59.5, cut=True), _call("H07", 60)])
    h07 = _device(report, "H07")
    assert h07.local_minutes == 60 and not h07.needs_check   # 59 min 30 s is shown as 60


def test_r1_an_incomplete_read_proposes_no_check():
    from app.agent.workflows.weekly_review import evidence

    result = _figure("handhelds_offline_minutes", 95, devices=[H07])
    assert evidence.check_due_facts("handhelds", 1, result)
    result["is_complete"] = False
    assert evidence.check_due_facts("handhelds", 1, result) == ()


def test_r1_a_site_reads_telemetry_of_every_warehouse_it_stands_for_whatever_the_company():
    from app.persistence.models.handheld_telemetry import HandheldEvent
    from app.services.scoped_data import DataScope, registry
    from app.services.scoped_data.scope import Place

    brighton = DataScope("hh", site_ids=("BRI",), company="701",
                         places=(Place("701", "BRI"), Place("702", "BRX")))
    sql = str(registry.AtHandheldSite(HandheldEvent).condition(brighton).compile(
        compile_kwargs={"literal_binds": True}))
    assert "'BRX'" in sql and "'BRI'" in sql


# ---- review 2 of chunk 423 ----

def test_r2_the_same_person_signing_in_again_ends_a_gap():
    sign_in = Event(device="H07", session="H07-s1", at=_at(785), user="PICKER1",
                    warehouse="BRI", is_call=False, is_cut=False, is_sign_in=True)
    page = build([_user_call("H07", 719, "PICKER1", cut=True), sign_in,
                  _user_call("H07", 786, "PICKER1", cut=True), _user_call("H07", 787, "PICKER1")],
                 start=START, end=END)
    assert len(page["scanners"][0]["cuts"]) == 2


def test_r2_two_warehouses_of_one_site_make_one_site_for_outages():
    events = [Event(device=d, session=f"{d}-s1", at=_at(m), user="P", warehouse=w,
                    is_call=True, is_cut=m < 860)
              for d, w in (("A", "BRI"), ("B", "BRI"), ("C", "BRX")) for m in (845, 855, 860)]
    split = ho.report_of(build(events, start=START, end=END), site_id="BRI", start=START,
                         end=END, has_data=True, is_complete=True)
    joined = ho.report_of(build(events, start=START, end=END), site_id="BRI", start=START,
                          end=END, has_data=True, is_complete=True,
                          site_of={"BRI": "BRI", "BRX": "BRI"})
    assert split.outages == () and len(joined.outages) == 1


def test_r2_the_gate_lets_a_site_alone_figure_through_another_company():
    from app.services.analytics_agent import metric_tools
    from app.services.scoped_data import DataScope
    from app.services.scoped_data.scope import Place

    # Brighton's only pair is 702/BRX, the person has company 701 selected
    brighton = DataScope("hh", site_ids=("BRI",), selected_site="BRI", company="701",
                         places=(Place("702", "BRX"),))
    assert brighton.site_places == ()
    assert metric_tools.authorize(brighton, {"metric": "handhelds_offline_minutes"}) is None


def test_r2_a_cut_telemetry_read_says_why_it_is_partial():
    import json

    from app.agent.runtime.governed import _result

    result = _figure("handhelds_offline_minutes", 40, devices=[H02])
    result["is_complete"] = False
    line = _result({"result": json.dumps(result)})[1]
    assert "telemetry read was cut at its limit" in line and "expected quantity" not in line


# ---- review 3 of chunk 423 ----

def test_r3_the_page_and_the_builder_agree_three_sites_are_no_outage():
    events = [Event(device=d, session=f"{d}-s1", at=_at(m), user="P", warehouse=w,
                    is_call=True, is_cut=m < 860)
              for d, w in (("A", "BRI"), ("B", "LON"), ("C", "BIC")) for m in (845, 855, 860)]
    page = build(events, start=START, end=END)
    assert page["summary"]["is_site_wide_outage"] is False
    assert page["summary"]["most_cut_off_at_once"] == 1


async def test_r3_a_warehouse_two_sites_list_belongs_to_neither():
    from app.persistence.repositories.site_repository import SiteRepository

    async with async_session() as db:
        repo = SiteRepository(db)
        if not (await db.execute(__import__("sqlalchemy").text(
                "SELECT 1 FROM customers WHERE customer_code = :c"), {"c": "hh423b"})).first():
            from app.persistence.models.customer import Customer
            db.add(Customer(customer_code="hh423b", name="probe", timezone="Europe/London"))
            await db.flush()
        await repo.upsert("hh423b", "BRI", "Brighton")
        await repo.upsert("hh423b", "LON", "London")
        await repo.set_places("hh423b", "BRI", [("701", "WH1"), ("701", "BRI")])
        await repo.set_places("hh423b", "LON", [("702", "WH1")])
        found = await ho.site_by_warehouse(db, "hh423b")
        await db.rollback()
    assert found == {"BRI": "BRI"}


# ---- review 4 of chunk 423 ----

def test_r4_an_outage_at_a_shared_warehouse_is_no_sites_outage():
    events = [Event(device=d, session=f"{d}-s1", at=_at(m), user="P", warehouse="WH1",
                    is_call=True, is_cut=m < 860) for d in ("A", "B", "C") for m in (845, 855, 860)]
    report = ho.report_of(build(events, start=START, end=END), site_id="BRI", start=START,
                          end=END, has_data=True, is_complete=True, site_of={"BRI": "BRI"})
    assert report.outages == () and len(report.unplaced_outages) == 1
    assert report.to_record()["site_wide_outages"] == 0


def test_r4_one_scanners_two_touching_gaps_count_it_once_on_the_page_too():
    from app.services.report_builders.scanner_timeline import sweep

    gaps = [("H07", _at(0), _at(10)), ("H07", _at(10), _at(20)), ("H02", _at(5), _at(15))]
    assert sweep(gaps, 3) == ([], 2)


def test_r4_a_cut_before_sign_in_takes_its_app_runs_site_on_both_paths():
    events = [Event(device="H07", session="H07-s1", at=_at(845), user=None, warehouse=None,
                    is_call=True, is_cut=True),
              Event(device="H07", session="H07-s1", at=_at(855), user=None, warehouse=None,
                    is_call=True, is_cut=True),
              Event(device="H07", session="H07-s1", at=_at(870), user="P", warehouse="BRI",
                    is_call=True, is_cut=False)]
    events += [_call(d, m, cut=m < 860) for d in ("H02", "H05") for m in (845, 855, 860)]
    page = build(events, start=START, end=END)
    report = ho.report_of(page, site_id="BRI", start=START, end=END, has_data=True,
                          is_complete=True)
    assert page["summary"]["is_site_wide_outage"] is True and len(report.outages) == 1


# ---- review 5 of chunk 423 ----

def test_r5_an_unresolved_code_never_joins_the_site_of_the_same_name():
    # Brighton (BRI) stands for BRX; warehouse BRI itself is listed by two sites, so it is no one's
    events = [Event(device=d, session=f"{d}-s1", at=_at(m), user="P", warehouse=w,
                    is_call=True, is_cut=m < 860)
              for d, w in (("A", "BRX"), ("B", "BRX"), ("C", "BRI")) for m in (845, 855, 860)]
    report = ho.report_of(build(events, start=START, end=END, site_of={"BRX": "BRI"}),
                          site_id="BRI", start=START, end=END, has_data=True, is_complete=True,
                          site_of={"BRX": "BRI"})
    assert report.outages == () and report.unplaced_outages == ()


def test_r5_overlapping_app_runs_count_the_lost_time_once():
    events = [Event(device="H07", session="H07-a", at=_at(540), user="P", warehouse="BRI", is_call=True, is_cut=True),
              Event(device="H07", session="H07-a", at=_at(575), user="P", warehouse="BRI", is_call=True, is_cut=True),
              Event(device="H07", session="H07-b", at=_at(550), user="P", warehouse="BRI", is_call=True, is_cut=True),
              Event(device="H07", session="H07-b", at=_at(585), user="P", warehouse="BRI", is_call=True, is_cut=True)]
    h07 = _device(_report(events), "H07")
    assert (h07.local_minutes, h07.local_gaps, h07.needs_check) == (45, 1, False)


def test_r5_two_reads_with_different_shared_warehouse_outages_are_not_stated():
    from app.agent.workflows.weekly_review import workers

    first = _figure("handhelds_offline_minutes", 0)
    second = _figure("handhelds_site_wide_outages", 0)
    first["evidence"]["unplaced_outages"] = [{**TUESDAY, "place": "WH1"}]
    second["evidence"]["unplaced_outages"] = [{**TUESDAY, "minutes": 15, "place": "WH1"}]
    assert workers._gaps_of(first) != workers._gaps_of(second)


# ---- review 6 of chunk 423 ----

def _ev(device, session, minutes, warehouse, *, cut=True, user="P"):
    return Event(device=device, session=session, at=_at(minutes), user=user, warehouse=warehouse,
                 is_call=True, is_cut=cut)


def test_r6_an_outage_takes_time_only_from_gaps_at_its_own_place():
    # H07 at Brighton 09:00-09:10, and of unknown place 09:09-10:15 in another app run;
    # a Brighton outage 09:20-10:10 (H02, H05, H08) must not shorten the unknown-place gap
    events = [_ev("H07", "H07-a", 540, "BRI"), _ev("H07", "H07-a", 550, "BRI"),
              _ev("H07", "H07-b", 549, None, user=None), _ev("H07", "H07-b", 615, None, user=None)]
    events += [_ev(d, f"{d}-s1", m, "BRI") for d in ("H02", "H05", "H08") for m in (560, 610)]
    report = ho.report_of(build(events, start=START, end=END), site_id="BRI", start=START,
                          end=END, has_data=True, is_complete=True)
    assert len(report.outages) == 1
    assert _device(report, "H07").local_minutes == 75 and _device(report, "H07").needs_check


def test_r6_two_tied_cuts_of_known_and_unknown_place_do_not_break_the_report():
    events = [_ev("H07", "H07-a", 540, "BRI"), _ev("H07", "H07-b", 540, None, user=None)]
    assert _device(_report(events), "H07").local_gaps == 1
