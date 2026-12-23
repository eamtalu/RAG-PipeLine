"""Chunk 371: the Scanners page's timelines, worked out from handheld events (pure, no database).

One row per scanner: when it was on, who was signed in and when, and when it was cut off from the
WMS (a run of calls that got no answer). The summary says how many scanners were on, how many
people signed in, how many scanners nobody signed in to, and the most scanners cut off at once:
three or more at once is a site-wide outage.
"""
from datetime import datetime, timedelta, timezone

from app.services.report_builders.scanner_timeline import Event, build

START = datetime(2026, 12, 17, 18, 0, tzinfo=timezone.utc)
END = START + timedelta(hours=72)


def _at(minutes: float) -> datetime:
    return START + timedelta(minutes=minutes)


def _call(device, minutes, *, cut=False, user="PICKER1", session=None, warehouse="AAA"):
    return Event(device=device, session=session or f"{device}-s1", at=_at(minutes), user=user,
                 warehouse=warehouse, is_call=True, is_cut=cut)


def _line(device, minutes, *, user=None, session=None, warehouse=None):
    """A line that is not a call: an app start, a sign-in, a crash."""
    return Event(device=device, session=session or f"{device}-s1", at=_at(minutes), user=user,
                 warehouse=warehouse, is_call=False, is_cut=False)


def _row(page, device):
    return next(s for s in page["scanners"] if s["device"] == device)


def test_a_scanner_is_on_from_its_first_to_its_last_line_of_each_app_run():
    page = build([_line("DEV1", 0), _call("DEV1", 30), _call("DEV1", 90),
                  _line("DEV1", 300, session="DEV1-s2"), _call("DEV1", 330, session="DEV1-s2")],
                 start=START, end=END)

    assert _row(page, "DEV1")["on"] == [
        {"from": _at(0).isoformat(), "to": _at(90).isoformat()},
        {"from": _at(300).isoformat(), "to": _at(330).isoformat()},
    ], "two app runs are two bars, with the gap between them left empty"


def test_signed_in_time_counts_only_lines_that_name_a_person():
    page = build([_line("DEV1", 0), _call("DEV1", 60, user="KLEE"), _call("DEV1", 120, user="KLEE"),
                  _line("DEV1", 130)], start=START, end=END)
    row = _row(page, "DEV1")

    assert row["signed_in"] == [{"user": "KLEE", "from": _at(60).isoformat(), "to": _at(120).isoformat()}]
    assert row["signed_in_minutes"] == 60
    assert row["users"] == ["KLEE"]


def test_a_scanner_nobody_signed_in_to_has_no_signed_in_time_and_is_counted_as_such():
    page = build([_call("DEV1", 0, user=None), _call("DEV1", 600, user=None), _call("DEV2", 5, user="KLEE")],
                 start=START, end=END)

    assert _row(page, "DEV1")["signed_in"] == [] and _row(page, "DEV1")["signed_in_minutes"] == 0
    assert page["summary"]["nobody_signed_in"] == 1
    assert page["summary"]["people_signed_in"] == 1
    assert page["summary"]["scanners_on"] == 2


def test_two_people_on_one_scanner_are_two_signed_in_spans_and_the_minutes_are_not_counted_twice():
    page = build([_call("DEV1", 0, user="KLEE"), _call("DEV1", 60, user="KLEE"),
                  _call("DEV1", 30, user="JSMITH", session="DEV1-s2"), _call("DEV1", 90, user="JSMITH", session="DEV1-s2")],
                 start=START, end=END)
    row = _row(page, "DEV1")

    assert [s["user"] for s in row["signed_in"]] == ["KLEE", "JSMITH"]
    assert row["signed_in_minutes"] == 90, "0 to 90 once, not 60 + 60"
    assert row["users"] == ["KLEE", "JSMITH"]


def test_a_cut_off_is_a_run_of_calls_with_no_answer_and_ends_with_the_next_call_that_got_through():
    page = build([_call("DEV1", 0), _call("DEV1", 10, cut=True), _call("DEV1", 15, cut=True),
                  _call("DEV1", 31, cut=True), _call("DEV1", 32), _call("DEV1", 40, cut=True)],
                 start=START, end=END)
    row = _row(page, "DEV1")

    assert row["cuts"] == [
        {"from": _at(10).isoformat(), "to": _at(31).isoformat(), "failed": 3, "is_recovered": True, "warehouse": "AAA"},
        {"from": _at(40).isoformat(), "to": _at(40).isoformat(), "failed": 1, "is_recovered": False, "warehouse": "AAA"},
    ]
    assert (row["calls"], row["failed"]) == (6, 4)


def test_a_line_that_is_not_a_call_never_ends_a_cut_off():
    # the same person's own line (a crash, a screen change); a sign-out or another person's
    # line does end it (chunk 423, tests/test_handheld_offline_chunk423.py)
    page = build([_call("DEV1", 0, cut=True), _line("DEV1", 5, user="PICKER1"), _call("DEV1", 9, cut=True)],
                 start=START, end=END)

    assert _row(page, "DEV1")["cuts"] == [
        {"from": _at(0).isoformat(), "to": _at(9).isoformat(), "failed": 2, "is_recovered": False, "warehouse": "AAA"}]


def test_two_scanners_cut_off_at_once_is_not_an_outage_three_is():
    two = build([_call("DEV1", 0, cut=True), _call("DEV1", 20, cut=True),
                 _call("DEV2", 10, cut=True), _call("DEV2", 15, cut=True),
                 _call("DEV3", 40, cut=True)], start=START, end=END)
    three = build([_call("DEV1", 0, cut=True), _call("DEV1", 20, cut=True),
                   _call("DEV2", 10, cut=True), _call("DEV2", 15, cut=True),
                   _call("DEV3", 12, cut=True)], start=START, end=END)

    assert two["summary"]["most_cut_off_at_once"] == 2 and two["summary"]["is_site_wide_outage"] is False
    assert three["summary"]["most_cut_off_at_once"] == 3 and three["summary"]["is_site_wide_outage"] is True


def test_a_cut_off_that_ends_when_another_starts_counts_them_together():
    page = build([_call("DEV1", 0, cut=True), _call("DEV1", 10, cut=True), _call("DEV2", 10, cut=True)],
                 start=START, end=END)

    assert page["summary"]["most_cut_off_at_once"] == 2


def test_the_scanners_cut_off_longest_come_first_then_the_latest_used():
    page = build([_call("QUIET", 500), _call("LATE", 900),
                  _call("SHORT", 0, cut=True), _call("SHORT", 2, cut=True),
                  _call("LONG", 0, cut=True), _call("LONG", 60, cut=True)], start=START, end=END)

    assert [s["device"] for s in page["scanners"]] == ["LONG", "SHORT", "LATE", "QUIET"]


def test_the_site_of_a_scanner_is_the_last_warehouse_its_lines_named():
    page = build([_call("DEV1", 0, warehouse="AAA"), _call("DEV1", 60, warehouse="BBB"), _line("DEV1", 90)],
                 start=START, end=END)

    assert _row(page, "DEV1")["site"] == "BBB"


def test_no_events_is_an_empty_page_with_a_zero_summary():
    page = build([], start=START, end=END)

    assert page["scanners"] == []
    assert page["summary"] == {"scanners_on": 0, "people_signed_in": 0, "nobody_signed_in": 0,
                               "scanners_cut_off": 0, "most_cut_off_at_once": 0, "is_site_wide_outage": False}
    assert page["window"] == {"start": START.isoformat(), "end": END.isoformat(), "hours": 72}
