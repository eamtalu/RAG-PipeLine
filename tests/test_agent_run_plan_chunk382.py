"""Chunk 382: the run plan - what the orchestrator does with the classifier's result.

`plan_run` is plain code: the same `IntentResult` always gives the same `RunSpec`. It picks
the outcome (answer, decline, short reply, ask, fixed reply), and for an answer the agent, the
tier and the tool groups. Doubt may widen what can be read; it never offers a write tool.
"""

import pytest

from app.agent.intent.decision import AMBIGUOUS, IntentResult
from app.agent.orchestration.run_plan import (
    ACTIONS,
    ANALYST,
    ANSWER,
    ASK,
    CANNOT_YET,
    DECLINE,
    SHORT_REPLY,
    plan_run,
)


def _intent(**over) -> IntentResult:
    fields = {"scope": "in_scope", "work": "lookup", "capabilities": frozenset({"analytics"}),
              "focus": "standalone"}
    fields.update(over)
    return IntentResult(**fields)


def _plan(presentation: bool = False, **over):
    return plan_run(_intent(**over), is_presentation_on=presentation)


# ── which outcome ───────────────────────────────────────────────────────────


def test_an_ordinary_question_is_answered():
    spec = _plan()
    assert (spec.outcome, spec.agent, spec.tier) == (ANSWER, ANALYST, "fast")
    assert spec.tool_groups == frozenset({"analytics"}) and spec.focus is None


def test_off_topic_is_declined_and_a_greeting_gets_a_short_reply_with_no_tools():
    declined, greeting = _plan(scope="out_of_scope"), _plan(scope="meta")
    assert (declined.outcome, declined.tool_groups, declined.agent) == (DECLINE, frozenset(), None)
    assert (greeting.outcome, greeting.tool_groups, greeting.tier) == (SHORT_REPLY, frozenset(), "small")


def test_a_request_nothing_can_serve_gets_the_fixed_reply():
    spec = _plan(capabilities=frozenset(), is_unsupported_candidate=True)
    assert (spec.outcome, spec.tool_groups, spec.agent) == (CANNOT_YET, frozenset(), None)


def test_an_unclear_subject_is_asked_about_with_the_subjects_to_offer():
    spec = _plan(focus=AMBIGUOUS, clarify_options=("s1", "s2"))
    assert (spec.outcome, spec.clarify_options, spec.tool_groups) == (ASK, ("s1", "s2"), frozenset())


def test_the_order_is_scope_then_cannot_yet_then_ask():
    assert _plan(scope="out_of_scope", focus=AMBIGUOUS, is_unsupported_candidate=True).outcome == DECLINE
    assert _plan(focus=AMBIGUOUS, capabilities=frozenset(),
                 is_unsupported_candidate=True).outcome == CANNOT_YET


# ── the agent and the tier ──────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("work", "agent", "tier"),
    [("lookup", ANALYST, "fast"), ("analysis", ANALYST, "standard"),
     ("diagnosis", ANALYST, "strong"), ("unknown", ANALYST, "strong"),
     ("action", ACTIONS, "standard")],
)
def test_each_kind_of_work_has_its_agent_and_tier(work, agent, tier):
    spec = _plan(work=work, capabilities=frozenset({"analytics", "tasks"}))
    assert (spec.agent, spec.tier) == (agent, tier)


def test_a_carried_subject_is_named_in_the_plan():
    assert _plan(focus="s3fa1c2d4").focus == "s3fa1c2d4"


# ── the tool groups ─────────────────────────────────────────────────────────


def test_capabilities_become_tool_groups():
    spec = _plan(work="diagnosis", capabilities=frozenset({"analytics", "logs"}))
    assert spec.tool_groups == frozenset({"analytics", "logs"})


def test_no_capability_in_doubt_offers_every_read_group_and_never_a_write_group():
    spec = _plan(work="unknown", capabilities=frozenset())
    assert spec.tool_groups == frozenset({"analytics", "logs"})


def test_write_tools_are_offered_only_for_an_action():
    wanted_tasks = frozenset({"analytics", "tasks"})
    assert "actions" not in _plan(work="lookup", capabilities=wanted_tasks).tool_groups
    assert "actions" not in _plan(work="unknown", capabilities=wanted_tasks).tool_groups
    assert "actions" in _plan(work="action", capabilities=wanted_tasks).tool_groups


def test_a_lookup_that_only_wants_tasks_can_still_read():
    # "what reminders do I have?" is a lookup: no write tool, and the read groups stay open
    spec = _plan(work="lookup", capabilities=frozenset({"tasks"}))
    assert spec.tool_groups == frozenset({"analytics", "logs"})


def test_an_action_reads_what_it_needs_and_always_keeps_its_own_tools():
    mixed = _plan(work="action", capabilities=frozenset({"analytics", "tasks"}))
    assert mixed.tool_groups == frozenset({"analytics", "actions"})
    # an allowed command made this an action although the model scored tasks low
    command = _plan(work="action", work_override="action", capabilities=frozenset())
    assert command.tool_groups == frozenset({"actions"}) and command.agent == ACTIONS


def test_an_allowed_command_is_never_a_cannot_yet():
    spec = _plan(work="action", work_override="action", capabilities=frozenset(),
                 is_unsupported_candidate=True)
    assert spec.outcome == ANSWER


def test_drawing_tools_are_added_only_when_switched_on_and_some_data_group_is_offered():
    assert "presentation" in _plan(presentation=True).tool_groups
    assert "presentation" not in _plan(presentation=False).tool_groups
    only_actions = _plan(presentation=True, work="action", work_override="action",
                         capabilities=frozenset())
    assert "presentation" not in only_actions.tool_groups
    assert _plan(presentation=True, scope="meta").tool_groups == frozenset()
