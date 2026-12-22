"""Chunk 406: a bare follow-up is not carried to an older subject, and the card reads plainly.

Found on dev, 22 December 2026. A person asked about short items, then about one route, then
"and the day before?". The classifier scored the older short-items subject 0.75 and the route
0.10, so the short items were carried without asking; the route, asked a minute later, was the
likelier meaning. When the card did appear, its buttons read "Shortfall<0, shortfall<0,
picked>0 by item number, lookup:item description.ItemDescription on yesterday, BRI, 1 min ago".

Owner, 22 December 2026 (Q1 a, Q2 a): a follow-up that names nothing and points back gets the
card unless the subject chosen is the latest one; the card's labels are plain words built from
the subject's fields. Every route, item and site here is invented.
"""

from datetime import datetime, timedelta, timezone

from app.agent.context.shortlist import shortlist
from app.agent.context.subject_labels import card_labels, label_of
from app.agent.context.subjects import FocusSubject
from app.agent.intent.bare_follow_up import is_bare_follow_up
from app.agent.intent.classifier import SubjectOption
from app.agent.intent.decision import AMBIGUOUS, OLDER_SUBJECT, Thresholds, decide
from app.agent.intent.scores import parse_scores

NOW = datetime(2026, 12, 22, 3, 10, tzinfo=timezone.utc)
SHORTS = SubjectOption(id="s1",
                       summary="site=BRI | chosen by a tool: where=shortfall<0 | 2 min ago")
ROUTE = SubjectOption(id="s2", summary="site=BRI | the person named: route=31 | 1 min ago",
                      is_latest=True)


def _scores(focus: dict[str, float], has_reference: float = 0.95):
    return parse_scores({
        "scope": {"in_scope": 0.97, "meta": 0.02, "out_of_scope": 0.01},
        "work": {"lookup": 0.3, "analysis": 0.3, "diagnosis": 0.2, "action": 0.05},
        "capabilities": {"analytics": 0.9, "logs": 0.05, "tasks": 0.01},
        "focus": focus,
        "signals": {"has_reference": has_reference, "unsupported": 0.0},
    }, ("s1", "s2"))


def _subject(sid: str, minutes_ago: int, site: str = "BRI", **fields) -> FocusSubject:
    return FocusSubject(id=sid, request_id=f"r-{sid}", site_id=site,
                        asked_at=NOW - timedelta(minutes=minutes_ago),
                        fields={k: str(v) for k, v in fields.items()},
                        sources={k: "tool_args" for k in fields})


# ── the decision ──

def test_a_bare_follow_up_carried_to_an_older_subject_asks_instead():
    intent = decide(_scores({"s1": 0.75, "s2": 0.10, "standalone": 0.15}), Thresholds(),
                    question="and the day before?", subjects=(SHORTS, ROUTE))
    assert intent.focus == AMBIGUOUS
    assert intent.clarify_options == ("s1", "s2")
    assert intent.focus_rule == OLDER_SUBJECT


def test_a_bare_follow_up_carried_to_the_latest_subject_is_carried():
    intent = decide(_scores({"s1": 0.10, "s2": 0.80, "standalone": 0.10}), Thresholds(),
                    question="and the day before?", subjects=(SHORTS, ROUTE))
    assert intent.focus == "s2"


def test_a_follow_up_that_names_what_it_means_keeps_the_older_subject():
    # "the short releases" says which subject is meant, so the person is not asked
    intent = decide(_scores({"s1": 0.85, "s2": 0.05, "standalone": 0.10}), Thresholds(),
                    question="back to the short releases, what about the day before?",
                    subjects=(SHORTS, ROUTE))
    assert intent.focus == "s1"


def test_without_a_known_latest_subject_the_rule_stays_out():
    unmarked = (SHORTS, SubjectOption(id="s2", summary=ROUTE.summary))
    intent = decide(_scores({"s1": 0.75, "s2": 0.10, "standalone": 0.15}), Thresholds(),
                    question="and the day before?", subjects=unmarked)
    assert intent.focus == "s1"


def test_a_question_that_does_not_point_back_is_left_alone():
    intent = decide(_scores({"s1": 0.75, "s2": 0.10, "standalone": 0.15}, has_reference=0.2),
                    Thresholds(), question="and the day before?", subjects=(SHORTS, ROUTE))
    assert intent.focus == "s1"


def test_which_follow_ups_count_as_bare():
    for bare in ("and the day before?", "what about yesterday?", "And the week before?",
                 "how about last week", "same again for the previous day please", "and on 20 Dec?"):
        assert is_bare_follow_up(bare), bare
    for named in ("and route 31?", "back to the short releases", "watch that route for me",
                  "is it still happening?", "and for London?", ""):
        assert not is_bare_follow_up(named), named


# ── the shortlist knows which subject is the latest ──

def test_the_shortlist_marks_the_latest_subject_only():
    listed = shortlist([_subject("s1", 2, where="shortfall<0"), _subject("s2", 1, route="31")],
                       question="and the day before?", now=NOW)
    assert {o.id: o.is_latest for o in listed.options} == {"s1": False, "s2": True}


# ── the card's labels ──

def test_the_card_from_dev_reads_in_plain_words():
    lookup = "item_number, lookup:item description.ItemDescription"
    older = _subject("s1", 3, where="shortfall<0, shortfall<0, picked>0",
                     tools="aggregate_releases", group_by=lookup, day="yesterday")
    resumed = _subject("s2", 1, where="shortfall<0, picked>0", tools="aggregate_releases",
                       group_by=lookup, day="2026-12-20")
    route = _subject("s3", 2, route="BRI31", tools="at_risk_vans", day="yesterday")
    assert card_labels((older, resumed, route), NOW) == {
        "s1": "Short items, partly picked - yesterday",
        "s2": "Short items, partly picked - 20 Dec",
        "s3": "Route BRI31 - yesterday",
    }


def test_measures_read_as_words_and_never_as_filters():
    assert label_of(_subject("a", 1, where="shortfall<0")) == "Short releases"
    assert label_of(_subject("a", 1, where="picked==0, shortfall<0",
                             group_by="item_number")) == "Short items, nothing picked"
    assert label_of(_subject("a", 1, where="picked==0, shortfall<0, picked>0",
                             group_by="item_number", day="2026-12-20")) == "Short items - 20 Dec"
    assert label_of(_subject("a", 1, metric="pick_rate", group_by="user", days="7")) == (
        "Pick rate by user - last 7 days")
    assert label_of(_subject("a", 1, tools="at_risk_vans, at_risk_history",
                             day="yesterday")) == "Vans at risk - yesterday"
    assert label_of(_subject("a", 1, route="14", start="2026-12-01", end="2026-12-07")) == (
        "Route 14 - 1 Dec to 7 Dec")


def test_a_subject_with_nothing_a_person_would_recognise_has_no_label():
    assert label_of(_subject("a", 1, where="status=3", day="yesterday")) == ""
    listed = shortlist([_subject("s1", 1, where="status=3", day="yesterday")],
                       question="and the day before?", now=NOW)
    assert not listed.is_recognisable("s1")


def test_two_sites_on_one_card_say_their_site_and_twins_say_their_age():
    brighton = _subject("s1", 4, site="BRI", route="14")
    london = _subject("s2", 2, site="LON", route="14")
    assert card_labels((brighton, london), NOW) == {"s1": "Route 14 at BRI",
                                                    "s2": "Route 14 at LON"}
    first, again = _subject("s1", 30, route="14"), _subject("s2", 2, route="14")
    assert card_labels((first, again), NOW) == {"s1": "Route 14, 30 min ago",
                                                "s2": "Route 14, 2 min ago"}
