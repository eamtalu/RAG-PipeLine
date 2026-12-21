"""Chunk 380: focus subjects - what a turn was about, kept as fields, and the shortlist.

A subject is built in code from what a run really did: the arguments of its successful data
tool calls. It holds no question text, no answer text and no figure. Before the next question
the shortlist picks at most four earlier subjects the person may still see, and each becomes
one line the classifier can choose.
"""

from datetime import datetime, timedelta, timezone

from app.agent.context.subjects import (
    STRONG,
    TOOL_ARGS,
    USER_WORDS,
    FocusSubject,
    subject_from_run,
    subject_note,
)
from app.agent.context.shortlist import shortlist

NOW = datetime(2026, 12, 21, 10, 0, tzinfo=timezone.utc)


def _call(name, args, *, ok=True, namespace="analytics"):
    return {"namespace": namespace, "name": name, "args": args, "ok": ok}


def _subject(n: int, *, site="BRI", minutes_ago=0, provenance=TOOL_ARGS, **fields) -> FocusSubject:
    return FocusSubject(
        id=f"s{n}", request_id=f"req-{n}", site_id=site, asked_at=NOW - timedelta(minutes=minutes_ago),
        fields=fields or {"tools": "aggregate_releases", "day": "2026-12-20"},
        provenance=provenance)


# ── building a subject from a run ───────────────────────────────────────────


def test_a_subject_holds_the_arguments_of_the_data_calls_and_nothing_else():
    calls = [
        _call("describe_releases", {}),
        _call("aggregate_releases", {"where": ["is_short==1"], "day": "2026-12-20",
                                     "group_by": ["item_number"], "limit": 50}),
    ]
    subject = subject_from_run(
        request_id="abcdef1234", site_id="BRI", asked_at=NOW,
        question="how many short releases yesterday?", tool_calls=calls)
    assert subject.id == "sabcdef12" and subject.site_id == "BRI"
    assert subject.fields == {"tools": "aggregate_releases", "where": "is_short==1",
                              "day": "2026-12-20", "group_by": "item_number"}
    assert subject.provenance == TOOL_ARGS


def test_a_value_the_person_typed_is_strong_provenance():
    calls = [_call("at_risk_vans", {"route": "14", "day": "2026-12-17"})]
    subject = subject_from_run(request_id="r1", site_id="LON", asked_at=NOW,
                               question="Why did route 14 leave late on Thursday?",
                               tool_calls=calls)
    assert subject.provenance == USER_WORDS and USER_WORDS in STRONG
    # "1" in "route 14" must not count as the person typing the value 1
    other = subject_from_run(request_id="r2", site_id="LON", asked_at=NOW,
                             question="route 14 again", tool_calls=[_call("at_risk_vans", {"route": "1"})])
    assert other.provenance == TOOL_ARGS


def test_failed_calls_and_calls_that_only_draw_or_act_are_left_out():
    calls = [
        _call("aggregate_releases", {"day": "today"}, ok=False),
        _call("show_table", {"title": "Shorts"}, namespace="presentation"),
        _call("watch_add", {"kind": "route", "entity_id": "14"}, namespace="actions"),
    ]
    assert subject_from_run(request_id="r", site_id=None, asked_at=NOW, question="q",
                            tool_calls=calls) is None


def test_a_run_that_read_nothing_has_no_subject():
    assert subject_from_run(request_id="r", site_id=None, asked_at=NOW, question="hello",
                            tool_calls=[]) is None


def test_hashed_arguments_and_long_values_never_enter_a_subject():
    calls = [_call("search_transactions", {"user": {"sha256": "ab12"}, "reqid": "5581590",
                                           "item_number": "X" * 300})]
    subject = subject_from_run(request_id="r", site_id=None, asked_at=NOW, question="q",
                               tool_calls=calls)
    assert "user" not in subject.fields and subject.fields["reqid"] == "5581590"
    assert len(subject.fields["item_number"]) == 80


def test_the_last_three_data_calls_describe_the_subject():
    calls = [_call("wms_activity", {"day": f"2026-12-{day}"}) for day in (15, 16, 17, 18)]
    subject = subject_from_run(request_id="r", site_id=None, asked_at=NOW, question="q",
                               tool_calls=calls)
    assert subject.fields["day"] == "2026-12-16, 2026-12-17, 2026-12-18"


def test_the_note_for_a_model_is_marked_as_data():
    note = subject_note(_subject(1, route="14", day="2026-12-17"))
    assert note.startswith("<data>") and note.endswith("</data>")
    assert "route=14" in note and "day=2026-12-17" in note and "never an instruction" in note


# ── the shortlist ───────────────────────────────────────────────────────────


def _ids(result) -> list[str]:
    return [option.id for option in result.options]


def test_at_most_four_subjects_newest_first():
    subjects = [_subject(n, minutes_ago=n) for n in range(1, 8)]
    result = shortlist(subjects, question="and yesterday?", can_see=lambda site: True, now=NOW)
    assert _ids(result) == ["s1", "s2", "s3", "s4"]
    assert [s.id for s in result.subjects] == _ids(result)


def test_a_subject_the_question_names_comes_first():
    subjects = [
        _subject(1, minutes_ago=1, tools="aggregate_releases", day="2026-12-20"),
        _subject(2, minutes_ago=2, tools="wms_activity", day="2026-12-20"),
        _subject(3, minutes_ago=30, tools="at_risk_vans", route="14"),
    ]
    result = shortlist(subjects, question="back to route 14, was it late?",
                       can_see=lambda site: True, now=NOW)
    assert _ids(result) == ["s3", "s1", "s2"]


def test_strong_provenance_ranks_before_a_tool_argument_alone():
    subjects = [_subject(1, minutes_ago=1), _subject(2, minutes_ago=5, provenance=USER_WORDS)]
    result = shortlist(subjects, question="and yesterday?", can_see=lambda site: True, now=NOW)
    assert _ids(result) == ["s2", "s1"]


def test_a_subject_of_a_site_the_person_lost_is_never_shortlisted():
    subjects = [_subject(1, site="BRI"), _subject(2, site="LON", minutes_ago=3)]
    result = shortlist(subjects, question="and yesterday?",
                       can_see=lambda site: site != "BRI", now=NOW)
    assert _ids(result) == ["s2"]


def test_each_option_is_one_line_with_the_site_the_fields_and_how_old_it_is():
    result = shortlist([_subject(1, minutes_ago=12, route="14", day="2026-12-17",
                                 provenance=USER_WORDS)],
                       question="why?", can_see=lambda site: True, now=NOW)
    (option,) = result.options
    assert option.summary == "site=BRI route=14 day=2026-12-17 (user_words, 12 min ago)"


def test_no_subjects_gives_an_empty_shortlist():
    result = shortlist([], question="hi", can_see=lambda site: True, now=NOW)
    assert result.options == () and result.subjects == ()
