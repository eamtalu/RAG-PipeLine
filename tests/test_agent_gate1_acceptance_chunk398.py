"""Chunk 398: Gate 1 acceptance gaps found when the design's tests were matched to real ones.

Design test 22: when the typed reply to a clarification makes the classifier fail again, the
person gets the plain request to rephrase: no second card, no tool call, no answer model.
"""

import pytest
from langchain_core.messages import AIMessage

from app.agent.gateway import replies
from tests.test_agent_clarification_card_chunk386 import MemoryChoices, _ask
from tests.test_agent_intent_shadow_chunk373 import SMALL, clean  # noqa: F401
from tests.test_analytics_agent_chunk124 import ScriptedModel

# ── design test 22 ──────────────────────────────────────────────────────────


async def test_a_typed_reply_to_a_card_that_fails_the_classifier_gets_the_plain_request(monkeypatch):
    failing = ScriptedModel(script=[AIMessage(content="It is a lookup.")], seen=[])
    choices = MemoryChoices()
    result, asked, row = await _ask(
        monkeypatch, classifier=failing, choices=choices, question="the first one",
        is_clarification_reply=True, site_id="BRI", asked_text="the first one")
    assert result.answer == replies.REPHRASE
    assert asked == [SMALL]  # the classifier only: no answer model was built
    assert not result.blocks and not result.tool_calls and choices.opened == []
    assert row["outcome"] == "clarified"


# ── design test 24: a failure after a proposed write does not start the run again ────


def _action_runner(monkeypatch) -> list:
    """The action tools answer from a counter, so a second proposal would be seen."""
    from app.services.analytics_agent import namespaces

    proposed: list = []

    async def run_action_tool(db, tenant, actor, site_id, name, args, **kwargs):
        proposed.append(name)
        return '{"ok": true, "text": "Watching route 14."}'

    monkeypatch.setattr(namespaces.action_tools, "run_action_tool", run_action_tool)
    return proposed


async def test_a_provider_failure_after_a_proposed_write_is_not_run_again(monkeypatch, caplog):
    from tests.test_agent_model_router_chunk167 import (
        FALLBACK, PRIMARY, FailingModel, _call, _factory, _run_settings)
    from tests.test_analytics_agent_chunk124 import CC

    proposed = _action_runner(monkeypatch)
    primary = FailingModel(script=[AIMessage(content="in_scope"), _call("watch_now", {"what": "route 14"})],
                           seen=[], fail_at=3)
    fallback = ScriptedModel(script=[AIMessage(content="in_scope"), _call("watch_now", {"what": "route 14"}),
                                     AIMessage(content="Watching it.")], seen=[])
    asked = _factory(monkeypatch, {PRIMARY: primary, FALLBACK: fallback})
    from app.agent.gateway import run_request
    from tests.agent_helpers import analytics_runtime, request_for

    # an honest failure reaches the channel, which tells the person; never a made-up success
    with pytest.raises(RuntimeError, match="503"):
        await run_request(request_for(CC, "watch route 14"), runtime=analytics_runtime(CC),
                          run_settings=_run_settings(fallbacks=(FALLBACK,)))
    assert proposed == ["watch_now"]          # proposed once, never a second time
    assert asked == [PRIMARY]                 # the fallback model was never built


async def test_a_provider_failure_after_only_a_read_still_uses_the_fallback(monkeypatch):
    from tests.test_agent_model_router_chunk167 import (
        FALLBACK, PRIMARY, FailingModel, _call, _factory, _run_settings)
    from tests.test_analytics_agent_chunk124 import CC

    primary = FailingModel(script=[AIMessage(content="in_scope"), _call("describe_releases")],
                           seen=[], fail_at=3)
    fallback = ScriptedModel(script=[AIMessage(content="in_scope"), _call("describe_releases"),
                                     AIMessage(content="There are releases.")], seen=[])
    asked = _factory(monkeypatch, {PRIMARY: primary, FALLBACK: fallback})
    from app.agent.gateway import run_request
    from tests.agent_helpers import analytics_runtime, request_for

    result = await run_request(request_for(CC, "what is there?"), runtime=analytics_runtime(CC),
                               run_settings=_run_settings(fallbacks=(FALLBACK,)))
    assert asked == [PRIMARY, FALLBACK] and result.answer == "There are releases."


async def test_a_draft_that_fails_its_checks_after_a_proposed_write_is_not_drafted_again(monkeypatch):
    from tests.test_agent_model_router_chunk167 import PRIMARY, _call, _factory, _run_settings
    from tests.test_analytics_agent_chunk124 import CC

    proposed = _action_runner(monkeypatch)
    # the answer states a figure no tool returned: without a write it would be nudged and redrafted
    model = ScriptedModel(script=[AIMessage(content="in_scope"), _call("watch_now", {"what": "route 14"}),
                                  AIMessage(content="Watching it. 2,417 releases were short.")], seen=[])
    _factory(monkeypatch, {PRIMARY: model})
    from app.agent.gateway import run_request
    from tests.agent_helpers import analytics_runtime, request_for

    result = await run_request(request_for(CC, "watch route 14"), runtime=analytics_runtime(CC),
                               run_settings=_run_settings())
    assert proposed == ["watch_now"] and result.retries == 0
    assert "2,417" not in result.answer  # the unbacked figure is still withheld


# ── design test 14: access removed while the answer was being prepared ───────


def _teams(monkeypatch, verdicts: list):
    """The real `_answer_question` with its neighbours stood in; `verdicts` are what the access
    check says each time it is asked (None = may ask)."""
    from types import SimpleNamespace

    from app import teams_question_steps as steps

    seen = SimpleNamespace(recorded=[], checks=0, ran=0)

    async def check_access(job):
        seen.checks += 1
        return verdicts[min(seen.checks, len(verdicts)) - 1]

    async def run_agent(job, history, progress):
        seen.ran += 1
        return {"answer": "14 releases were short at Brighton.", "tool_calls": [], "blocks": []}

    async def record_exchange(job, payload):
        seen.recorded.append(payload.answer)

    async def nothing(*args, **kwargs):
        return None

    async def no_history(*args, **kwargs):
        return []

    async def fresh(space):
        return {}

    async def resolve_customer(tenant_id):
        return "test_c398"

    monkeypatch.setattr(steps, "check_access", check_access)
    monkeypatch.setattr(steps, "run_agent", run_agent)
    monkeypatch.setattr(steps, "record_exchange", record_exchange)
    monkeypatch.setattr(steps, "view_of_test_data", nothing)
    monkeypatch.setattr(steps, "load_history", no_history)
    monkeypatch.setattr(steps, "progress_factory", lambda job: None)
    monkeypatch.setattr(steps, "read_freshness", fresh)
    monkeypatch.setattr(steps, "resolve_customer", resolve_customer)
    return steps, seen


def _teams_job():
    from app.services.teams.contracts import QuestionJob

    return QuestionJob(job_id="j-398", tenant_id="t", customer_code="test_c398",
                       conversation_id="conv", sender_object_id="u-1", sender_name="Priya",
                       question="how many shorts today?", source="tab", site_id="BRI")


async def test_an_answer_is_not_sent_to_someone_who_lost_access_while_it_was_prepared(monkeypatch):
    refusal = "You no longer have access to eSmart Eye."
    steps, seen = _teams(monkeypatch, [None, refusal])
    answered = await steps.TeamsQuestionHandler().answer(_teams_job())
    assert seen.ran == 1 and seen.checks == 2
    assert answered.payload.status == "error" and answered.payload.answer == refusal
    assert "14 releases" not in answered.payload.model_dump_json()
    assert seen.recorded == []  # the answer never enters the history either


async def test_an_answer_is_sent_when_access_still_holds(monkeypatch):
    steps, seen = _teams(monkeypatch, [None, None])
    answered = await steps.TeamsQuestionHandler().answer(_teams_job())
    assert answered.payload.status == "ok" and "14 releases" in answered.payload.answer
    assert seen.checks == 2 and seen.recorded == ["14 releases were short at Brighton."]


# ── design test 12: no profile can switch off a platform check ──────────────


def test_every_shipped_profile_runs_every_platform_check():
    from pathlib import Path

    import app.agent.profiles as profiles
    from app.agent.profiles import read_profile
    from app.agent.runtime.pipeline import PLATFORM_GUARDS, missing_guards

    files = sorted(Path(profiles.__file__).parent.glob("*.yaml"))
    assert len(files) >= 2
    for path in files:  # every profile file, also one added later
        assert missing_guards(read_profile(path).guards) == [], path.name
    assert missing_guards(["manipulation", "fabrication"]) == ["topic_gate", "ungrounded"]
    assert set(PLATFORM_GUARDS) == {"manipulation", "topic_gate", "fabrication", "ungrounded"}


@pytest.mark.parametrize("dropped", ["manipulation", "topic_gate", "fabrication", "ungrounded"])
def test_a_profile_that_leaves_out_a_platform_check_cannot_be_run(tmp_path, dropped):
    from app.agent.profiles import read_profile
    from app.agent.runtime.grounded import GroundedAgent
    from app.agent.runtime.pipeline import PLATFORM_GUARDS
    from tests.agent_helpers import AgentWithChosenChecks, tool_registry
    from tests.test_agent_profiles_chunk162 import _write

    kept = [name for name in PLATFORM_GUARDS if name != dropped]
    profile = read_profile(_write(tmp_path, "custom", guards=kept))
    with pytest.raises(ValueError, match=f"leaves out.*{dropped}.*cannot switch one off"):
        GroundedAgent("test_c398", profile=profile, registry=tool_registry())
    # only the tests' own agent may, and it is not importable from the application
    assert AgentWithChosenChecks("test_c398", profile=profile, registry=tool_registry())
    assert GroundedAgent.required_guards == PLATFORM_GUARDS


def test_no_setting_and_no_application_code_can_shorten_the_required_checks():
    import subprocess

    found = subprocess.run(["grep", "-rn", "required_guards", "app"], capture_output=True, text=True)
    lines = [line for line in found.stdout.splitlines() if "__pycache__" not in line]
    # the one place that sets it, and the one place that reads it, both in the runtime
    assert lines and all(line.startswith("app/agent/runtime/grounded.py") for line in lines), lines
