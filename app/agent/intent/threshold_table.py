"""The tuned thresholds as a setting: one set of numbers per classifier model.

`AGENT_CLASSIFIER_THRESHOLDS` is JSON, model string -> the numbers `scripts/eval_classifier.py`
printed for that model. A set is all or nothing: every number must be there, so a model never
decides with half its own thresholds and half another model's defaults. A model that is not in
the table gets the untuned defaults, and the version "untuned" in every result says so.
"""

from __future__ import annotations

import json
from dataclasses import asdict
from typing import Any

from app.agent.intent.decision import Thresholds
from app.agent.intent.scores import WORK_KINDS

SETTING = "AGENT_CLASSIFIER_THRESHOLDS"
NUMBERS = (
    "out_of_scope", "meta", "capability_exclude", "focus_margin", "focus_min", "has_reference",
    "unsupported",
)
KEYS = frozenset({"version", "work", *NUMBERS})


def parse_thresholds(raw: str) -> dict[str, Thresholds]:
    """The thresholds of the setting's JSON by model string, refused with the setting's name
    when malformed.

    >>> parse_thresholds("")
    {}
    >>> table = parse_thresholds(format_thresholds("m", Thresholds(version="m/1")).partition("=")[2])
    >>> table["m"].version, table["m"].work["lookup"]
    ('m/1', 0.6)
    """
    if not raw.strip():
        return {}
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"{SETTING} is not valid JSON: {exc}") from None
    if not isinstance(data, dict):
        raise ValueError(f"{SETTING} must be a JSON object of model string to thresholds")
    return {model: _thresholds_of(model, entry) for model, entry in data.items()}


def format_thresholds(model: str, thresholds: Thresholds) -> str:
    """One model's thresholds as the line to put in the environment.

    (the model string, its tuned Thresholds) -> 'AGENT_CLASSIFIER_THRESHOLDS={"<model>": {...}}'
    """
    return f"{SETTING}={json.dumps({model: asdict(thresholds)}, sort_keys=True)}"


def _thresholds_of(model: str, entry: Any) -> Thresholds:
    """One model's checked set.

    ({"version": "v", "out_of_scope": 0.9, ..., "work": {4 kinds}}) -> Thresholds ;
    (a number missing, above 1 or not a number; a kind of work missing) -> ValueError
    """
    where = f"{SETTING}: {model!r}"
    if not isinstance(entry, dict):
        raise ValueError(f"{where} must be an object of thresholds")
    unknown = sorted(set(entry) - KEYS)
    if unknown:
        raise ValueError(f"{where} has unknown keys {unknown}")
    missing = sorted(KEYS - set(entry))
    if missing:
        raise ValueError(f"{where} needs {missing}")
    if not isinstance(entry["version"], str) or not entry["version"].strip():
        raise ValueError(f"{where} needs a version that names the model and its tuning run")
    work = entry["work"]
    if not isinstance(work, dict) or set(work) != set(WORK_KINDS):
        raise ValueError(f"{where}: work must have exactly the kinds {list(WORK_KINDS)}")
    return Thresholds(
        version=entry["version"].strip(),
        work={kind: _number(f"{where}: work.{kind}", work[kind]) for kind in WORK_KINDS},
        **{name: _number(f"{where}: {name}", entry[name]) for name in NUMBERS},
    )


def _number(where: str, value: Any) -> float:
    """A threshold from 0 to 1; True and False are not numbers here.

    ("…: meta", 0.8) -> 0.8 ; ("…: meta", "high") -> ValueError naming the setting and the field
    """
    is_number = isinstance(value, (int, float)) and not isinstance(value, bool)
    if not is_number or not 0.0 <= value <= 1.0:
        raise ValueError(f"{where} must be a number from 0 to 1")
    return float(value)

