"""Chunk 397: the classifier eval can offer subjects as the lines production sends.

Since chunk 380 the classifier is offered each earlier subject as a line of fields, not as a
sentence. The labelled cases keep both forms of every subject, and a run names the one it
measures, so the focus numbers can be measured on what the classifier really sees.
"""

import pytest

from app.agent.evals.cases import load_cases, parse_cases
from tests.test_agent_classifier_evals_chunk375 import CASES_FILE

RAW = {
    "subjects": {"route_14": "Route 14 left London two hours late"},
    "subject_fields": {"route_14": "site=LON | the person named: route=14 | 6 min ago"},
    "cases": [{"id": "c1", "split": "tune", "q": "why was it late?", "subjects": ["route_14"],
               "scope": "in_scope", "work": "diagnosis", "needs": ["analytics"], "focus": "route_14"}],
}


def test_sentences_are_the_default_and_fields_are_chosen_by_name():
    assert parse_cases(RAW).cases[0].subjects[0].summary == "Route 14 left London two hours late"
    as_fields = parse_cases(RAW, subject_format="fields").cases[0]
    assert as_fields.subjects[0].summary == "site=LON | the person named: route=14 | 6 min ago"
    assert as_fields.focus == parse_cases(RAW).cases[0].focus  # the label does not move


def test_a_subject_without_a_field_line_is_refused_by_name():
    raw = {**RAW, "subject_fields": {}}
    with pytest.raises(ValueError, match="route_14.*subject_fields"):
        parse_cases(raw, subject_format="fields")
    with pytest.raises(ValueError, match="subject_format"):
        parse_cases(RAW, subject_format="prose")


def test_every_subject_of_the_real_cases_has_a_field_line_in_the_production_shape():
    as_fields = load_cases(CASES_FILE, subject_format="fields")
    lines = {option.summary for case in as_fields.cases for option in case.subjects}
    assert len(lines) >= 13
    for line in lines:
        assert line.startswith("site=") and line.endswith("ago") and " | " in line, line
    assert len(as_fields.cases) == len(load_cases(CASES_FILE).cases)
