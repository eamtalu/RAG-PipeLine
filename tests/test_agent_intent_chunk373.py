"""The intent classifier's scores and decision (chunk 373): plain code, no model.

A small model will score a question; this chunk is what happens to those scores. `parse_scores`
checks the reply and refuses anything malformed with a named reason. `decide` turns checked
scores into an `IntentResult` by fixed thresholds, so the same scores always give the same route.
"""

import math

import pytest

from app.agent.intent.decision import AMBIGUOUS, STANDALONE, UNKNOWN, Thresholds, decide
from app.agent.intent.scores import ClassifierFailure, ClassifierScores, parse_scores

SHORTLIST = ("s1", "s3a", "s3b")
T = Thresholds()


def _raw(**over) -> dict:
    """The classifier's reply for turn 4: "Back to Brighton shorts. What about yesterday?"."""
    raw = {
        "scope": {"in_scope": 0.97, "meta": 0.02, "out_of_scope": 0.01},
        "work": {"lookup": 0.82, "analysis": 0.14, "diagnosis": 0.03, "action": 0.01},
        "capabilities": {"analytics": 0.95, "logs": 0.06, "tasks": 0.02},
        "focus": {"s1": 0.91, "s3a": 0.02, "s3b": 0.03, "standalone": 0.04},
        "signals": {"has_reference": 0.88, "unsupported": 0.01},
    }
    # the two signals are one group in the form; a test names them as it always did
    for name in ("has_reference", "unsupported"):
        if name in over:
            raw["signals"] = {**raw["signals"], name: over.pop(name)}
    raw.update(over)
    return raw


def _scores(**over) -> ClassifierScores:
    shortlist = over.pop("shortlist", SHORTLIST)
    return parse_scores(_raw(**over), shortlist)


# ============================================================ 1. checking the reply


def test_a_well_formed_reply_becomes_scores():
    scores = _scores()
    assert scores.work["lookup"] == pytest.approx(0.82)
    assert scores.capabilities == {"analytics": 0.95, "logs": 0.06, "tasks": 0.02}
    assert scores.focus["s1"] == pytest.approx(0.91) and scores.has_reference == 0.88


def test_a_choice_may_add_up_to_less_than_one_and_the_rest_is_doubt():
    # the model is not sure of any kind of work: nothing is scaled up to look confident
    scores = _scores(work={"lookup": 0.30, "analysis": 0.20, "diagnosis": 0.05, "action": 0.05})
    assert scores.work["lookup"] == pytest.approx(0.30)
    assert decide(scores, Thresholds()).work == "unknown"


def test_a_choice_that_adds_up_to_more_than_one_is_scaled_down():
    scores = _scores(work={"lookup": 1.0, "analysis": 1.0, "diagnosis": 0.0, "action": 0.0})
    assert sum(scores.work.values()) == pytest.approx(1.0)
    assert scores.work["lookup"] == pytest.approx(0.5)


def test_a_greeting_has_no_kind_of_work_at_all():
    scores = _scores(work=dict.fromkeys(("lookup", "analysis", "diagnosis", "action"), 0))
    assert sum(scores.work.values()) == 0
    assert decide(scores, Thresholds()).work == "unknown"


def test_one_subject_scored_on_its_own_is_kept_as_the_model_gave_it():
    scores = _scores(focus={"standalone": 0.8}, shortlist=())
    assert scores.focus == {"standalone": 0.8}


def test_with_no_subject_on_offer_a_focus_of_zero_means_there_was_nothing_to_choose():
    scores = _scores(focus={"standalone": 0}, has_reference=0.1, shortlist=())
    assert decide(scores, Thresholds()).focus == STANDALONE


def test_independent_capability_scores_are_never_corrected():
    scores = _scores(capabilities={"analytics": 0.71, "logs": 0.64, "tasks": 0.02})
    assert scores.capabilities == {"analytics": 0.71, "logs": 0.64, "tasks": 0.02}


@pytest.mark.parametrize("change, reason", [
    ({"scope": None}, "schema"),
    ({"extra": 1}, "schema"),
    ({"work": {"lookup": 1.0}}, "schema"),
    ({"capabilities": {"analytics": 0.9, "logs": 0.1}}, "schema"),
    ({"has_reference": "yes"}, "bad_score"),
    ({"unsupported": 1.4}, "bad_score"),
    ({"has_reference": True}, "bad_score"),
    ({"capabilities": {"analytics": -0.1, "logs": 0.1, "tasks": 0.0}}, "bad_score"),
    ({"scope": {"in_scope": math.nan, "meta": 0.5, "out_of_scope": 0.5}}, "bad_score"),
    ({"scope": {"in_scope": 0, "meta": 0, "out_of_scope": 0}}, "bad_score"),
    ({"focus": {"s1": 0, "s3a": 0, "s3b": 0, "standalone": 0}}, "bad_score"),
    ({"signals": {"has_reference": 0.5}}, "schema"),
    ({"signals": 0.5}, "schema"),
    ({"focus": {"s1": 0.5, "s9": 0.3, "s3b": 0.1, "standalone": 0.1}}, "unknown_focus"),
    ({"focus": {"s1": 0.9, "standalone": 0.1}}, "schema"),
])
def test_a_malformed_reply_is_a_classifier_failure_with_its_reason(change, reason):
    if "scope" in change and change["scope"] is None:
        raw = _raw()
        del raw["scope"]
    else:
        raw = _raw(**change)
    with pytest.raises(ClassifierFailure) as failure:
        parse_scores(raw, SHORTLIST)
    assert failure.value.reason == reason


def test_a_reply_that_is_not_an_object_is_a_schema_failure():
    with pytest.raises(ClassifierFailure) as failure:
        parse_scores(["lookup"], SHORTLIST)
    assert failure.value.reason == "schema"


def test_with_no_shortlist_the_only_focus_option_is_standalone():
    scores = _scores(focus={"standalone": 1.0}, shortlist=())
    assert scores.focus == {"standalone": 1.0}


# ============================================================ 2. the decision


def test_turn_four_is_a_lookup_on_analytics_about_the_first_subject():
    intent = decide(_scores(), T)
    assert (intent.scope, intent.work, intent.focus) == ("in_scope", "lookup", "s1")
    assert intent.capabilities == frozenset({"analytics"})
    assert not intent.needs_clarification and not intent.is_unsupported_candidate


def test_a_clearly_off_topic_message_is_out_of_scope():
    intent = decide(_scores(scope={"in_scope": 0.02, "meta": 0.01, "out_of_scope": 0.97}), T)
    assert intent.scope == "out_of_scope"


def test_a_greeting_is_meta_and_doubt_lets_the_question_through():
    assert decide(_scores(scope={"in_scope": 0.05, "meta": 0.9, "out_of_scope": 0.05}), T).scope == "meta"
    assert decide(_scores(scope={"in_scope": 0.3, "meta": 0.1, "out_of_scope": 0.6}), T).scope == "in_scope"


def test_work_that_no_option_wins_clearly_is_unknown():
    work = {"lookup": 0.05, "analysis": 0.46, "diagnosis": 0.44, "action": 0.05}
    assert decide(_scores(work=work), T).work == UNKNOWN


def test_a_command_fixes_the_work_whatever_the_model_scored():
    intent = decide(_scores(capabilities={"analytics": 0.6, "logs": 0.0, "tasks": 0.03}), T,
                    work_override="action")
    assert intent.work == "action" and intent.work_override == "action"


def test_a_capability_is_left_out_only_when_clearly_not_needed():
    capabilities = {"analytics": 0.71, "logs": 0.11, "tasks": 0.09}
    assert decide(_scores(capabilities=capabilities), T).capabilities == frozenset({"analytics", "logs"})


def test_a_request_nothing_serves_is_an_unsupported_candidate():
    intent = decide(_scores(capabilities={"analytics": 0.04, "logs": 0.02, "tasks": 0.05},
                            unsupported=0.93), T)
    assert intent.is_unsupported_candidate and intent.capabilities == frozenset()


def test_low_scores_alone_never_make_an_unsupported_candidate():
    low = {"analytics": 0.04, "logs": 0.02, "tasks": 0.05}
    assert not decide(_scores(capabilities=low, unsupported=0.4), T).is_unsupported_candidate
    wanted = {"analytics": 0.5, "logs": 0.02, "tasks": 0.05}
    assert not decide(_scores(capabilities=wanted, unsupported=0.93), T).is_unsupported_candidate


def test_an_allowed_command_is_never_an_unsupported_candidate():
    intent = decide(_scores(capabilities={"analytics": 0.04, "logs": 0.02, "tasks": 0.05},
                            unsupported=0.93), T, work_override="action")
    assert not intent.is_unsupported_candidate


# ------------------------------------------------------------ focus, first match wins


def test_rule_1_no_saved_subject_and_the_question_points_back_asks_to_rephrase():
    intent = decide(_scores(focus={"standalone": 1.0}, has_reference=0.93, shortlist=()), T)
    assert (intent.focus, intent.needs_clarification, intent.clarify_options) == (AMBIGUOUS, True, ())


def test_rule_1_no_saved_subject_and_a_complete_question_stands_alone():
    intent = decide(_scores(focus={"standalone": 1.0}, has_reference=0.1, shortlist=()), T)
    assert (intent.focus, intent.needs_clarification) == (STANDALONE, False)


def test_rule_2_two_subjects_too_close_offers_both_closest_first():
    focus = {"s1": 0.04, "s3a": 0.48, "s3b": 0.44, "standalone": 0.04}
    intent = decide(_scores(focus=focus), T)
    assert (intent.focus, intent.clarify_options) == (AMBIGUOUS, ("s3a", "s3b"))


def test_rule_2_a_subject_too_close_to_standalone_offers_that_subject():
    focus = {"s1": 0.45, "s3a": 0.02, "s3b": 0.03, "standalone": 0.50}
    intent = decide(_scores(focus=focus), T)
    assert (intent.focus, intent.clarify_options) == (AMBIGUOUS, ("s1",))


def test_rule_3_standalone_wins_but_the_question_points_back_asks():
    focus = {"s1": 0.10, "s3a": 0.05, "s3b": 0.05, "standalone": 0.80}
    intent = decide(_scores(focus=focus, has_reference=0.9), T)
    assert (intent.focus, intent.clarify_options) == (AMBIGUOUS, ("s1", "s3a", "s3b"))


def test_rule_3_standalone_wins_on_a_complete_question():
    focus = {"s1": 0.10, "s3a": 0.05, "s3b": 0.05, "standalone": 0.80}
    assert decide(_scores(focus=focus, has_reference=0.2), T).focus == STANDALONE


def test_rule_4_a_weak_leader_asks_when_the_question_points_back_else_stands_alone():
    focus = {"s1": 0.45, "s3a": 0.25, "s3b": 0.2, "standalone": 0.10}
    assert decide(_scores(focus=focus, has_reference=0.9), T).focus == AMBIGUOUS
    assert decide(_scores(focus=focus, has_reference=0.2), T).focus == STANDALONE


def test_rule_5_a_clear_leader_is_carried():
    assert decide(_scores(), T).focus == "s1"


def test_the_result_names_the_thresholds_it_was_decided_with():
    assert decide(_scores(), Thresholds(version="t-7")).thresholds_version == "t-7"
