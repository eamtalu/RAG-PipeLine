"""Chunk 403: a question that names a new thing in its own words starts a new topic.

Seen on dev, 22 December 2026: after "which items were short yesterday?", the person asked
"was route 14 late yesterday?". The classifier said the question does not point back
(has_reference 0.10) and still scored the earlier stock subject 0.85, and the code carried that
subject. Now, when the question does not point back and names a thing (route 14) the subject does
not hold, it stands alone. A question that points back keeps its subject, and two subjects that
cannot be told apart still ask.
"""

import pytest

from app.agent.intent.classifier import SubjectOption
from app.agent.intent.decision import STANDALONE, AMBIGUOUS, Thresholds, decide
from app.agent.intent.scores import parse_scores
from app.agent.intent.topic_switch import is_new_topic, named_things, summary_fields

ITEMS = SubjectOption(
    "s1", "site=BRI | chosen by a tool: day=yesterday where=shortfall<0 group_by=item_number | 1 min ago")
ROUTE = SubjectOption(
    "s2", "site=BRI | the person named: route=BRI14 | chosen by a tool: day=yesterday | 2 min ago")
PROSE = SubjectOption("s3", "Short releases at Brighton today: 14 of 212 releases were short")


def _scores(focus: dict, has_reference: float, subjects=(ITEMS,)):
    raw = {
        "scope": {"in_scope": 0.9, "meta": 0.02, "out_of_scope": 0.08},
        "work": {"lookup": 0.3, "analysis": 0.3, "diagnosis": 0.3, "action": 0.05},
        "capabilities": {"analytics": 0.75, "logs": 0.35, "tasks": 0.05},
        "focus": focus,
        "signals": {"has_reference": has_reference, "unsupported": 0.05},
    }
    return parse_scores(raw, [subject.id for subject in subjects])


# ── what the question names ─────────────────────────────────────────────────


@pytest.mark.parametrize("question, named", [
    ("was route 14 late yesterday?", {"route": "14"}),
    ("did request 5581590 go through?", {"reqid": "5581590"}),
    ("stock of item 100230 at London", {"item_number": "100230"}),
    ("why did delivery 0089123 leave late", {"delivery_number": "0089123"}),
    ("which items were short yesterday?", {}),
    ("watch that route for me", {}),
    ("show me the last 14 days", {}),
])
def test_a_thing_is_named_only_by_its_label_and_a_value(question, named):
    assert named_things(question) == named


def test_the_fields_of_a_subject_line_are_read_back():
    assert summary_fields(ROUTE.summary) == {"site": "BRI", "route": "BRI14", "day": "yesterday"}
    assert summary_fields(PROSE.summary) == {}


@pytest.mark.parametrize("question, subject, expected", [
    ("was route 14 late yesterday?", ITEMS, True),       # a route the items subject never had
    ("was route 14 late the day before?", ROUTE, False),  # the same route, by its number
    ("and route 15?", ROUTE, True),                       # another route
    ("which items were short yesterday?", ITEMS, False),  # names nothing
    ("was route 14 late?", PROSE, True),                  # a sentence that never mentions a route
])
def test_a_new_topic_is_a_named_thing_the_subject_does_not_hold(question, subject, expected):
    assert is_new_topic(question, subject.summary) is expected


# ── the decision ────────────────────────────────────────────────────────────


def test_a_standalone_route_question_drops_the_old_stock_subject():
    """The dev case: has_reference 0.10, the stock subject scored 0.85."""
    scores = _scores({"s1": 0.85, "standalone": 0.15}, has_reference=0.1)
    intent = decide(scores, Thresholds(), question="was route 14 late yesterday?",
                    subjects=(ITEMS,))
    assert intent.focus == STANDALONE


def test_a_follow_up_that_points_back_keeps_its_subject_even_when_it_names_a_new_value():
    scores = _scores({"s2": 0.9, "standalone": 0.1}, has_reference=0.9, subjects=(ROUTE,))
    intent = decide(scores, Thresholds(), question="and route 15?", subjects=(ROUTE,))
    assert intent.focus == "s2"


def test_a_follow_up_that_names_nothing_keeps_its_subject():
    """'watch that route for me' scored has_reference 0.35 in the eval; it names no value."""
    scores = _scores({"s2": 0.9, "standalone": 0.07}, has_reference=0.35, subjects=(ROUTE,))
    intent = decide(scores, Thresholds(), question="watch that route for me", subjects=(ROUTE,))
    assert intent.focus == "s2"


def test_two_subjects_that_cannot_be_told_apart_still_ask():
    scores = _scores({"s1": 0.45, "s2": 0.45, "standalone": 0.1}, has_reference=0.9,
                     subjects=(ITEMS, ROUTE))
    intent = decide(scores, Thresholds(), question="and the day before?", subjects=(ITEMS, ROUTE))
    assert intent.focus == AMBIGUOUS and set(intent.clarify_options) == {"s1", "s2"}


def test_without_the_question_the_decision_is_unchanged():
    scores = _scores({"s1": 0.85, "standalone": 0.15}, has_reference=0.1)
    assert decide(scores, Thresholds()).focus == "s1"
