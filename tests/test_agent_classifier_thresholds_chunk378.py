"""Chunk 378: the tuned thresholds are a setting, one set per classifier model.

A 0.8 from one model does not mean a 0.8 from another, so `AGENT_CLASSIFIER_THRESHOLDS` holds
the numbers by model string. Shadow mode decides with the set of the model that scored, and a
model without its own set gets the untuned defaults, said so in the trace.
"""

import dataclasses
import json

import pytest

from app.agent.gateway import snapshot_settings
from app.agent.intent.decision import Thresholds
from app.agent.intent.threshold_table import SETTING, format_thresholds, parse_thresholds
from tests.test_agent_intent_chunk373 import _raw
from tests.test_agent_intent_shadow_chunk373 import (  # noqa: F401 - autouse fixture
    PRIMARY,
    SMALL,
    _answering,
    _classifying,
    _events,
    _run,
    clean,
)

HAIKU = "bedrock_converse:eu.anthropic.claude-haiku-5-5"


def _entry(**over) -> dict:
    entry = {
        "version": "haiku-5-5/instructions-3/1", "out_of_scope": 0.9, "meta": 0.8,
        "work": {"lookup": 0.9, "analysis": 0.5, "diagnosis": 0.5, "action": 0.7},
        "capability_exclude": 0.3, "focus_margin": 0.3, "focus_min": 0.7, "has_reference": 0.4,
        "unsupported": 0.9,
    }
    entry.update(over)
    return entry


def _table(**over) -> str:
    return json.dumps({HAIKU: _entry(**over)})


# ── reading the setting ─────────────────────────────────────────────────────


def test_an_empty_setting_holds_no_thresholds():
    assert parse_thresholds("") == {} and parse_thresholds("  ") == {}


def test_a_model_gets_exactly_the_numbers_it_was_tuned_to():
    thresholds = parse_thresholds(_table())[HAIKU]
    assert thresholds.version == "haiku-5-5/instructions-3/1"
    assert thresholds.work == {"lookup": 0.9, "analysis": 0.5, "diagnosis": 0.5, "action": 0.7}
    assert (thresholds.out_of_scope, thresholds.meta, thresholds.unsupported) == (0.9, 0.8, 0.9)
    assert (thresholds.capability_exclude, thresholds.focus_margin) == (0.3, 0.3)
    assert (thresholds.focus_min, thresholds.has_reference) == (0.7, 0.4)


@pytest.mark.parametrize(
    ("raw", "problem"),
    [
        ("{not json", "not valid JSON"),
        ("[1]", "JSON object"),
        (json.dumps({HAIKU: 0.5}), "object"),
        (_table(version=""), "version"),
        (_table(focus_min=1.4), "focus_min"),
        (_table(meta="high"), "meta"),
        (_table(meta=True), "meta"),
        (_table(work={"lookup": 0.9}), "work"),
        (_table(work={"lookup": 0.9, "analysis": 0.5, "diagnosis": 0.5, "action": 2}), "action"),
        (_table(colour=1), "colour"),
        (json.dumps({HAIKU: {"version": "v"}}), "out_of_scope"),
    ],
)
def test_a_malformed_setting_is_refused_with_its_name(raw, problem):
    with pytest.raises(ValueError, match=rf"{SETTING}.*{problem}"):
        parse_thresholds(raw)


def test_tuned_thresholds_are_printed_as_the_setting_and_read_back_unchanged():
    tuned = parse_thresholds(_table())[HAIKU]
    line = format_thresholds(HAIKU, tuned)
    assert line.startswith(f"{SETTING}=")
    assert parse_thresholds(line.partition("=")[2])[HAIKU] == tuned


def test_the_snapshot_reads_the_setting(monkeypatch):
    from app.settings import settings
    monkeypatch.setattr(settings, "agent_classifier_thresholds", _table())
    assert snapshot_settings().classifier_thresholds[HAIKU].work["lookup"] == 0.9


def test_a_run_without_the_setting_has_no_tuned_thresholds():
    assert snapshot_settings().classifier_thresholds == {}


# ── shadow mode decides with the scoring model's own set ────────────────────


def _lookup_at(score: float) -> dict:
    rest = round((1 - score) / 3, 4)
    return _raw(focus={"standalone": 1.0}, has_reference=0.1,
                work={"lookup": score, "analysis": rest, "diagnosis": rest, "action": rest})


async def _decided(monkeypatch, thresholds: str) -> dict:
    result, _ = await _run(
        monkeypatch, {PRIMARY: _answering(), SMALL: _classifying(_lookup_at(0.7))},
        thresholds=thresholds)
    (event,) = _events(result, "intent")
    return json.loads(event["detail"])


async def test_the_scoring_models_own_thresholds_decide(monkeypatch):
    table = json.dumps({SMALL: _entry(version="small/1")})
    decided = await _decided(monkeypatch, table)
    # lookup scored 0.7; this model's tuned threshold for lookup is 0.9
    assert decided["work"] == "unknown" and decided["thresholds_version"] == "small/1"


async def test_a_model_without_its_own_set_uses_the_untuned_defaults(monkeypatch):
    decided = await _decided(monkeypatch, _table())  # a set for another model only
    assert decided["work"] == "lookup" and decided["thresholds_version"] == "untuned"
    assert Thresholds().version == "untuned"


def test_the_answer_settings_are_untouched_by_the_table():
    rs = snapshot_settings()
    changed = dataclasses.replace(rs, classifier_thresholds=parse_thresholds(_table()))
    assert changed.model == rs.model and changed.routes == rs.routes
