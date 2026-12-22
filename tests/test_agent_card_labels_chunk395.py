"""Chunk 395: the clarification card's buttons read like a person wrote them.

The classifier is offered each earlier subject as a line of fields ("site=BRI | the person
named: route=14 | ..."). That line used to be the button's text too. A person now reads
"Route 14 - 17 Dec" (chunk 406); the classifier's line is unchanged.
"""

from datetime import datetime, timedelta, timezone

from app.agent.context.shortlist import summary_of
from app.agent.context.subject_labels import label_of
from app.agent.context.subjects import FocusSubject

NOW = datetime(2026, 12, 21, 10, 0, tzinfo=timezone.utc)


def _subject(minutes_ago=12, site="BRI", **fields) -> FocusSubject:
    typed = fields.pop("typed", ())
    sources = {key: ("user_words" if key in typed else "tool_args") for key in fields}
    return FocusSubject(id="s1", request_id="r1", site_id=site,
                        asked_at=NOW - timedelta(minutes=minutes_ago),
                        fields={k: str(v) for k, v in fields.items()}, sources=sources)


def test_a_thing_and_a_day_read_as_a_phrase():
    # chunk 406: the site and the age are left out; the person sees their site already
    subject = _subject(route="14", day="2026-12-17", typed=("route",))
    assert label_of(subject) == "Route 14 - 17 Dec"


def test_several_things_are_joined_and_named_in_plain_words():
    subject = _subject(item_number="100230", reqid="5581590", minutes_ago=180)
    assert label_of(subject) == "Item 100230, request 5581590"


def test_a_range_of_days_and_a_count_of_days():
    assert label_of(_subject(route="14", start="2026-12-01", end="2026-12-07")) == (
        "Route 14 - 1 Dec to 7 Dec")
    assert label_of(_subject(user="OPRACHASUK", days="10")) == "User OPRACHASUK - last 10 days"


def test_a_subject_with_no_named_thing_says_what_it_measured():
    subject = _subject(where="shortfall<0", group_by="item_number", day="2026-09-18")
    assert label_of(subject) == "Short items - 18 Sep"


def test_every_site_still_gives_a_label_and_an_empty_subject_gives_none():
    assert label_of(_subject(site=None, route="14")) == "Route 14"
    assert label_of(_subject(site="all")) == ""


def test_a_day_that_is_not_a_date_is_shown_as_written():
    assert label_of(_subject(route="14", day="yesterday")) == "Route 14 - yesterday"


def test_the_classifiers_line_is_unchanged():
    subject = _subject(route="14", day="2026-12-17", typed=("route",))
    assert summary_of(subject, NOW) == (
        "site=BRI | the person named: route=14 | chosen by a tool: day=2026-12-17 | 12 min ago")


# ── the card and the question in words use the readable line ─────────────────


async def test_the_card_and_the_reply_show_readable_lines_and_the_classifier_gets_fields(monkeypatch):
    from tests.test_agent_clarification_card_chunk386 import MemoryChoices, _ask, _unclear

    classifier = _unclear()
    result, _, _ = await _ask(monkeypatch, classifier=classifier, choices=MemoryChoices(),
                              site_id="BRI", asked_text="and yesterday?")
    (card,) = result.blocks
    labels = [option["label"] for option in card["options"]]
    # every card ends with the way out, "A new question" (chunk 404)
    assert labels == ["Route 14 - 17 Dec", "Item 100230", "A new question"]
    for label in labels:
        assert f"- {label}" in result.answer
    assert "site=" not in result.answer
    # the classifier still chooses from the lines of fields
    assert "the person named: route=14" in str(classifier.messages)
