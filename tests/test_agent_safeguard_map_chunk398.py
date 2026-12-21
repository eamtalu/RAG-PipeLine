"""Chunk 398: the map of mandatory safeguards is true.

`app/agent/safeguards.py` names every platform safeguard, the stage it belongs to, the code
that runs it and the test that proves it. Each check stays at the boundary it protects; the map
only says where. These tests fail when the map points at code or a test that is not there, when
a profile could leave a platform check out, or when the developer map document misses one.
"""

import ast
import importlib
from pathlib import Path

import pytest

from app.agent import safeguards
from app.agent.runtime.grounded import GroundedAgent
from app.agent.runtime.pipeline import GUARD_NAMES, PLATFORM_GUARDS

ROOT = Path(__file__).resolve().parents[1]
ENTRIES = safeguards.SAFEGUARDS


def _resolve(dotted: str):
    module_name, _, attributes = dotted.partition(":")
    target = importlib.import_module(module_name)
    for attribute in attributes.split("."):
        target = getattr(target, attribute)
    return target


def test_every_safeguard_has_a_known_stage_and_a_unique_name():
    names = [entry.name for entry in ENTRIES]
    assert len(names) == len(set(names))
    assert {entry.stage for entry in ENTRIES} <= set(safeguards.STAGES)
    # the draft checks and the delivery checks are separate stages: a correct answer can
    # still be unsafe to send
    assert safeguards.DRAFT != safeguards.DELIVERY
    assert any(e.stage == safeguards.DRAFT for e in ENTRIES)
    assert any(e.stage == safeguards.DELIVERY for e in ENTRIES)


@pytest.mark.parametrize("entry", ENTRIES, ids=lambda e: e.name)
def test_the_code_a_safeguard_names_exists(entry):
    assert callable(_resolve(entry.runs_in)) or isinstance(_resolve(entry.runs_in), type)


@pytest.mark.parametrize("entry", ENTRIES, ids=lambda e: e.name)
def test_the_test_a_safeguard_names_exists(entry):
    path, _, function = entry.proven_by.partition("::")
    tree = ast.parse((ROOT / path).read_text())
    defined = {node.name for node in ast.walk(tree)
               if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}
    assert function in defined, f"{entry.proven_by} is not defined"


def test_the_profile_listed_platform_checks_are_exactly_the_mandatory_guards():
    listed = tuple(e.name for e in ENTRIES if e.is_listed_by_profile)
    assert listed == PLATFORM_GUARDS
    assert set(PLATFORM_GUARDS) <= set(GUARD_NAMES)
    assert GroundedAgent.required_guards == PLATFORM_GUARDS
    # a profile may add checks of its own beside them, from this list only
    assert not (set(safeguards.PROFILE_CHECKS) & set(PLATFORM_GUARDS))


def test_the_developer_map_names_every_safeguard_and_its_test():
    text = (ROOT / "docs" / "agent-safeguards.md").read_text()
    for entry in ENTRIES:
        assert f"`{entry.name}`" in text, entry.name
        assert entry.proven_by.partition("::")[2] in text, entry.name


def test_every_entry_says_when_it_runs_and_the_stages_follow_the_request():
    assert all(entry.runs_when.strip() for entry in ENTRIES)
    assert safeguards.STAGES == ("admission", "input", "model_call", "tool_call", "draft",
                                 "delivery")


def test_a_profiles_order_applies_inside_a_stage_only(tmp_path):
    """A profile that lists the draft checks first still runs every input check first."""
    from app.agent.profiles import load_profile
    from app.agent.runtime.pipeline import build_pipeline

    pipeline = build_pipeline(["fabrication", "ungrounded", "topic_gate", "manipulation"],
                              profile=load_profile("analytics"), gate=None)
    assert [g.name for g in pipeline.pre] == ["topic_gate", "manipulation"]
    assert [g.name for g in pipeline.post] == ["fabrication", "ungrounded"]
