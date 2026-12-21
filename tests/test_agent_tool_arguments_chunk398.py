"""Chunk 398, design test 18: a tool's arguments are checked against its own form first.

Before a tool's code runs, the arguments a model gave are checked against the tool's input
schema. A value that is plainly the right thing in the wrong type is converted ("7" for a
whole number); anything else is refused with a sentence the model can correct, and the tool's
code never runs. Nothing missing is guessed, and no access rule is touched.
"""

import json

import pytest

from app.agent.capabilities.arguments import KNOWN_KEYWORDS, checked_arguments
from tests.agent_helpers import context_for, request_for, tool_registry

SCHEMA = {
    "type": "object",
    "properties": {
        "days": {"type": "integer"},
        "site": {"type": "string", "enum": ["BRI", "LON"]},
        "ratio": {"type": "number"},
        "with_total": {"type": "boolean"},
        "where": {"type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": 2},
        "note": {"type": "string", "maxLength": 5},
    },
    "required": ["days"],
    "additionalProperties": False,
}


def _ok(args):
    clean, problems = checked_arguments(SCHEMA, args)
    assert problems == [], problems
    return clean


def _refused(args) -> str:
    clean, problems = checked_arguments(SCHEMA, args)
    assert problems and clean is None
    return " ".join(problems)


# ── what is accepted, and the few narrow conversions ────────────────────────


def test_arguments_that_fit_are_passed_on_unchanged():
    args = {"days": 7, "site": "BRI", "ratio": 0.5, "with_total": True, "where": ["a"], "note": "ok"}
    assert _ok(args) == args


@pytest.mark.parametrize("given, wanted", [
    ({"days": "7"}, {"days": 7}), ({"days": " 14 "}, {"days": 14}), ({"days": 7.0}, {"days": 7}),
    ({"days": 1, "ratio": "0.25"}, {"days": 1, "ratio": 0.25}),
    ({"days": 1, "ratio": 2}, {"days": 1, "ratio": 2}),
    ({"days": 1, "with_total": "true"}, {"days": 1, "with_total": True}),
    ({"days": 1, "with_total": "False"}, {"days": 1, "with_total": False}),
])
def test_a_value_that_is_plainly_right_in_the_wrong_type_is_converted(given, wanted):
    assert _ok(given) == wanted


def test_an_empty_optional_value_is_left_out_and_never_filled_in():
    assert _ok({"days": 3, "site": None, "where": None}) == {"days": 3}


# ── what is refused ─────────────────────────────────────────────────────────


@pytest.mark.parametrize("args, words", [
    ({"days": "many"}, "days must be a whole number"),
    ({"days": 7.5}, "days must be a whole number"),
    ({"days": True}, "days must be a whole number"),
    ({}, "days is required"),
    ({"days": None}, "days is required"),
    ({"days": 3, "site": "LDS"}, "site must be one of BRI, LON"),
    ({"days": 3, "site": 4}, "site must be text"),
    ({"days": 3, "extra": 1}, "extra is not an argument of this tool"),
    ({"days": 3, "where": "a"}, "where must be a list"),
    ({"days": 3, "where": []}, "where needs at least 1"),
    ({"days": 3, "where": ["a", "b", "c"]}, "where takes at most 2"),
    ({"days": 3, "where": ["a", 2]}, "where[1] must be text"),
    ({"days": 3, "note": "too long"}, "note is longer than 5"),
    ({"days": 3, "with_total": "maybe"}, "with_total must be true or false"),
    ({"days": 3, "ratio": "half"}, "ratio must be a number"),
])
def test_anything_else_is_refused_with_a_sentence_that_names_the_argument(args, words):
    assert words in _refused(args)


def test_every_problem_is_named_at_once():
    assert _refused({"days": "many", "site": "LDS"}).count("must be") == 2


def test_arguments_that_are_not_an_object_are_refused():
    clean, problems = checked_arguments(SCHEMA, ["days", 7])
    assert clean is None and "arguments must be an object" in problems[0]


def test_a_schema_that_allows_extra_arguments_keeps_them():
    open_schema = {"type": "object", "properties": {"days": {"type": "integer"}}}
    assert checked_arguments(open_schema, {"days": "2", "other": "x"}) == ({"days": 2, "other": "x"}, [])


# ── every real tool is covered ──────────────────────────────────────────────


def _keywords(node, found, in_properties=False):
    if isinstance(node, dict):
        for key, value in node.items():
            if not in_properties:
                found.add(key)
            _keywords(value, found, in_properties=(key == "properties" and not in_properties))
    elif isinstance(node, list):
        for value in node:
            _keywords(value, found)


def test_the_check_understands_every_keyword_the_real_tools_use():
    found: set[str] = set()
    specs = [spec for ns in tool_registry()._namespaces.values() for spec in ns.specs]
    assert len(specs) > 30
    for spec in specs:
        _keywords(spec.input_schema, found)
    assert found <= KNOWN_KEYWORDS, sorted(found - KNOWN_KEYWORDS)


# ── through the registry: the tool's code never runs ────────────────────────


async def test_refused_arguments_never_reach_the_tools_code(monkeypatch):
    from app.agent.capabilities.registry import ToolRegistry
    from app.agent.capabilities.spec import Namespace, ToolSpec
    from app.agent.profiles import read_profile
    from app.agent.runtime.trace import RunTrace
    from tests.test_analytics_agent_chunk124 import CC

    ran: list = []

    async def runner(context, request, name, args):
        ran.append(dict(args))
        return json.dumps({"rows": 1})

    spec = ToolSpec.from_dict("t", {"name": "count_days", "description": "d", "input_schema": SCHEMA})
    registry = ToolRegistry([Namespace(name="t", specs=(spec,), runner=runner)])
    trace = RunTrace()
    run = registry._executor(registry._namespaces["t"], spec, context_for(CC), request_for(CC, "q"),
                             trace)
    refused = json.loads(await run("count_days", {"days": "many"}))
    assert "days must be a whole number" in refused["error"] and ran == []
    assert trace.tool_calls[-1]["ok"] is False
    assert json.loads(await run("count_days", {"days": "7", "site": None})) == {"rows": 1}
    assert ran == [{"days": 7}]
