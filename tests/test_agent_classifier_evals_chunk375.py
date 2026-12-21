"""Chunk 375: the classifier's release evals - labelled cases, grading, metrics and tuning.

Everything here runs without a model: scores are written by hand, so the grading rules and the
threshold tuning are proven on their own. `scripts/eval_classifier.py` feeds the same functions
with a real model's scores.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from app.agent.evals.cases import CaseSet, EvalCase, load_cases, parse_cases
from app.agent.evals.grading import gate_misses, grade, grades_for, summarise
from app.agent.evals.tuning import tune
from app.agent.intent.decision import AMBIGUOUS, IntentResult, Thresholds
from app.agent.intent.scores import parse_scores
from app.agent.orchestration.tiers import tier_for_work

CASES_FILE = Path(__file__).parent / "evals" / "classifier.yaml"


def _raw(**overrides) -> dict:
    case = {"id": "c1", "split": "tune", "q": "how many short releases today?",
            "scope": "in_scope", "work": "lookup", "needs": ["analytics"]}
    case.update(overrides)
    return {"glossary": {"sites": ["Brighton"]},
            "subjects": {"shorts": "Short releases at Brighton today", "call": "Call 4471 failed"},
            "cases": [case]}


def _case(**overrides) -> EvalCase:
    return parse_cases(_raw(**overrides)).cases[0]


def _intent(**overrides) -> IntentResult:
    fields = {"scope": "in_scope", "work": "lookup", "capabilities": frozenset({"analytics"}),
              "focus": "standalone"}
    fields.update(overrides)
    return IntentResult(**fields)


def _scores(*, work=None, scope=None, capabilities=None, focus=None, has_reference=0.1,
            unsupported=0.02, shortlist=()):
    return parse_scores(
        {
            "scope": scope or {"in_scope": 0.96, "meta": 0.02, "out_of_scope": 0.02},
            "work": work or {"lookup": 0.85, "analysis": 0.05, "diagnosis": 0.05, "action": 0.05},
            "capabilities": capabilities or {"analytics": 0.95, "logs": 0.03, "tasks": 0.02},
            "focus": focus or {**dict.fromkeys(shortlist, 0.0), "standalone": 1.0},
            "signals": {"has_reference": has_reference, "unsupported": unsupported},
        },
        shortlist,
    )


# ── which tier a kind of work needs ─────────────────────────────────────────


@pytest.mark.parametrize(
    ("work", "tier"),
    [("lookup", "fast"), ("analysis", "standard"), ("diagnosis", "strong"),
     ("action", "standard"), ("unknown", "strong")],
)
def test_each_kind_of_work_has_its_tier(work, tier):
    assert tier_for_work(work) == tier


def test_a_kind_of_work_nobody_defined_is_refused():
    with pytest.raises(ValueError, match="poetry"):
        tier_for_work("poetry")


# ── the labelled cases ──────────────────────────────────────────────────────


def test_a_case_shows_the_model_neutral_subject_ids():
    case = _case(subjects=["call", "shorts"], focus="shorts")
    assert [s.id for s in case.subjects] == ["s1", "s2"]
    assert case.subjects[1].summary == "Short releases at Brighton today"
    assert case.focus == "s2"


def test_a_case_defaults_to_a_question_that_stands_alone():
    case = _case()
    assert case.focus == "standalone" and case.subjects == () and not case.is_unsupported


@pytest.mark.parametrize(
    ("overrides", "problem"),
    [
        ({"split": "holdout"}, "split"),
        ({"scope": "maybe"}, "scope"),
        ({"work": "poetry"}, "work"),
        ({"needs": ["email"]}, "needs"),
        ({"subjects": ["nobody"]}, "nobody"),
        ({"focus": "shorts"}, "focus"),
        ({"colour": "red"}, "colour"),
    ],
)
def test_a_malformed_case_is_refused_with_its_id(overrides, problem):
    with pytest.raises(ValueError, match=rf"c1.*{problem}"):
        parse_cases(_raw(**overrides))


def test_two_cases_with_one_id_are_refused():
    raw = _raw()
    raw["cases"].append(dict(raw["cases"][0]))
    with pytest.raises(ValueError, match="c1.*twice"):
        parse_cases(raw)


def test_an_in_scope_case_must_say_its_work_unless_it_is_unsupported():
    with pytest.raises(ValueError, match="c1.*work"):
        parse_cases(_raw(work=None))
    assert _case(work=None, needs=[], unsupported=True).is_unsupported


def test_the_shipped_set_loads_and_both_splits_cover_every_label():
    case_set = load_cases(CASES_FILE)
    assert isinstance(case_set, CaseSet) and len(case_set.cases) >= 80
    for split in ("tune", "test"):
        cases = [c for c in case_set.cases if c.split == split]
        assert len(cases) >= 35, split
        assert {c.work for c in cases} >= {"lookup", "analysis", "diagnosis", "action"}, split
        assert {c.scope for c in cases} == {"in_scope", "meta", "out_of_scope"}, split
        assert any(c.focus == AMBIGUOUS for c in cases), split
        assert any(c.focus.startswith("s") and c.focus != "standalone" for c in cases), split
        assert any(c.is_unsupported for c in cases), split


def test_the_shipped_set_names_no_real_customer():
    text = CASES_FILE.read_text().lower()
    for word in ("tmp-live", "tmp-test", "menu partnership", "becsi"):
        assert word not in text


# ── grading one case ────────────────────────────────────────────────────────


def test_a_right_answer_has_no_error():
    result = grade(_case(), _intent())
    assert result.is_scope_right and result.is_work_right and result.is_focus_right
    assert not (result.is_under_routed or result.has_missed_capability or result.is_failure)


def test_work_sent_to_a_weaker_tier_is_under_routed():
    result = grade(_case(work="diagnosis"), _intent(work="analysis"))
    assert result.is_under_routed and not result.is_work_right and not result.is_over_routed


def test_unknown_work_is_over_routed_never_under_routed():
    result = grade(_case(work="lookup"), _intent(work="unknown"))
    assert result.is_over_routed and not result.is_under_routed


def test_two_kinds_on_one_tier_are_wrong_but_not_under_routed():
    result = grade(_case(work="analysis", needs=["analytics"]), _intent(work="action"))
    assert not result.is_work_right and not result.is_under_routed and not result.is_over_routed


def test_a_warehouse_question_that_is_declined_is_wrongly_stopped():
    result = grade(_case(), _intent(scope="out_of_scope"))
    assert result.is_wrongly_stopped and not result.is_work_judged and not result.is_focus_judged


def test_a_needed_tool_group_left_out_is_a_missed_capability():
    result = grade(_case(needs=["analytics", "logs"]), _intent())
    assert result.has_missed_capability and result.offered == 1


def test_carrying_the_wrong_subject_is_a_wrong_carryover():
    case = _case(subjects=["shorts", "call"], focus="shorts")
    assert grade(case, _intent(focus="s2")).is_wrong_carryover
    assert grade(_case(subjects=["shorts"]), _intent(focus="s1")).is_wrong_carryover
    assert not grade(case, _intent(focus="s1")).is_wrong_carryover


def test_a_question_asked_without_need_and_a_question_not_asked():
    clear = _case(subjects=["shorts"], focus="shorts")
    unclear = _case(subjects=["shorts", "call"], focus="ambiguous")
    assert grade(clear, _intent(focus=AMBIGUOUS)).is_unneeded_question
    assert grade(unclear, _intent(focus="standalone")).is_missed_question
    assert grade(unclear, _intent(focus="s1")).is_missed_question
    assert grade(unclear, _intent(focus=AMBIGUOUS)).is_focus_right


def test_the_unsupported_flag_is_graded_both_ways():
    unsupported = _case(work=None, needs=[], unsupported=True)
    assert grade(unsupported, _intent(capabilities=frozenset())).is_missed_unsupported
    assert grade(_case(), _intent(is_unsupported_candidate=True)).is_false_unsupported


def test_a_classifier_failure_is_counted_and_judged_on_nothing_else():
    result = grade(_case(), None)
    assert result.is_failure and not (result.is_work_judged or result.is_focus_judged)


# ── the totals ──────────────────────────────────────────────────────────────


def test_the_summary_reports_each_error_with_its_sample_count():
    grades = [
        grade(_case(id="a"), _intent()),
        grade(_case(id="b", work="diagnosis"), _intent(work="lookup")),
        grade(_case(id="c"), _intent(scope="out_of_scope")),
        grade(_case(id="d"), None),
    ]
    summary = summarise(grades)
    assert summary["cases"] == 4
    assert summary["failures"] == {"count": 1, "of": 4, "rate": 0.25}
    assert summary["wrongly_stopped"] == {"count": 1, "of": 3, "rate": 0.3333}
    assert summary["under_routed"] == {"count": 1, "of": 2, "rate": 0.5}
    assert summary["work_right"] == {"count": 1, "of": 2, "rate": 0.5}


def test_an_empty_sample_has_no_rate():
    assert summarise([])["under_routed"] == {"count": 0, "of": 0, "rate": None}


def test_the_release_gate_names_every_limit_that_is_missed():
    grades = [grade(_case(id="a", work="diagnosis"), _intent(work="lookup"))]
    misses = gate_misses(summarise(grades))
    assert misses == ["under_routed: 1 of 1 (100.0%) is not under the limit of 2.0%"]
    assert gate_misses(summarise([grade(_case(), _intent())])) == []


def test_a_metric_nobody_sampled_misses_the_gate():
    assert "under_routed: no sample" in gate_misses(summarise([]))


# ── tuning the thresholds ───────────────────────────────────────────────────


def test_tuning_raises_a_threshold_until_weak_guesses_go_to_the_strong_tier():
    # the model says "lookup" at 0.65 for what is really a diagnosis, and at 0.85 when it is right
    scored = [
        (_case(id="a", work="diagnosis"),
         _scores(work={"lookup": 0.65, "analysis": 0.05, "diagnosis": 0.25, "action": 0.05})),
        (_case(id="b", work="lookup"), _scores()),
    ]
    untuned = summarise(grades_for(scored, Thresholds()))
    tuned = tune(scored, version="test-model.1")
    assert untuned["under_routed"]["count"] == 1
    assert summarise(grades_for(scored, tuned))["under_routed"]["count"] == 0
    assert summarise(grades_for(scored, tuned))["work_right"]["count"] == 1
    assert 0.65 < tuned.work["lookup"] <= 0.85
    assert tuned.version == "test-model.1"


def test_tuning_keeps_a_needed_capability_the_model_scored_low():
    scored = [(_case(needs=["analytics", "logs"]),
               _scores(capabilities={"analytics": 0.9, "logs": 0.08, "tasks": 0.01}))]
    tuned = tune(scored, version="v")
    assert tuned.capability_exclude <= 0.08
    assert not summarise(grades_for(scored, tuned))["missed_capability"]["count"]


def test_tuning_stops_a_wrong_carryover_by_asking():
    # two subjects 0.2 apart, and the likelier one is the wrong one
    case = _case(subjects=["shorts", "call"], focus="ambiguous")
    scored = [(case, _scores(shortlist=("s1", "s2"), has_reference=0.9,
                             focus={"s1": 0.58, "s2": 0.38, "standalone": 0.04}))]
    assert summarise(grades_for(scored, Thresholds()))["missed_question"]["count"] == 1
    tuned = tune(scored, version="v")
    assert summarise(grades_for(scored, tuned))["missed_question"]["count"] == 0


def test_tuning_with_nothing_to_learn_from_returns_the_most_careful_values():
    tuned = tune([], version="v")
    assert tuned.work["lookup"] >= Thresholds().work["lookup"]
    assert tuned.capability_exclude <= Thresholds().capability_exclude


def test_grading_a_failed_reply_in_a_scored_set():
    scored = [(_case(), None)]
    assert summarise(grades_for(scored, Thresholds()))["failures"]["count"] == 1


# ── collecting a model's scores under a spend limit ─────────────────────────

from app.agent.contracts import ModelPrice  # noqa: E402
from app.agent.evals.collecting import (  # noqa: E402
    Reply,
    SpendMeter,
    replies_from_json,
    replies_to_json,
    score_cases,
    scored_pairs,
)
from app.agent.intent.scores import ClassifierFailure  # noqa: E402


class _ScriptedClassifier:
    """Stands in for `QuestionClassifier`: one scripted outcome per call, and a usage report."""

    def __init__(self, outcomes, meter: SpendMeter, tokens: int = 1000):
        self._outcomes, self._meter, self._tokens = list(outcomes), meter, tokens
        self.asked: list[tuple[str, tuple[str, ...]]] = []

    async def score(self, question, *, subjects, glossary, timeout_seconds):
        self.asked.append((question, tuple(s.id for s in subjects)))
        self._meter.record(ms=120, ok=True, usage={"input_tokens": self._tokens, "output_tokens": 0})
        outcome = self._outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


def _meter(limit_usd: float = 1.0) -> SpendMeter:
    return SpendMeter(price=ModelPrice(input_per_million=10.0, output_per_million=50.0),
                      limit_usd=limit_usd)


def test_the_meter_adds_up_what_the_calls_cost():
    meter = _meter()
    meter.record(ms=100, ok=True, usage={"input_tokens": 100_000, "output_tokens": 10_000})
    meter.record(ms=300, ok=False, usage=None)
    assert meter.calls == 2 and meter.spent_usd == pytest.approx(1.5)
    assert meter.is_spent and meter.latencies_ms == [100, 300]


@pytest.mark.asyncio
async def test_every_case_is_scored_and_a_failure_keeps_its_reason():
    meter = _meter()
    cases = [_case(id="a"), _case(id="b", subjects=["shorts"], focus="shorts")]
    classifier = _ScriptedClassifier([_scores(), ClassifierFailure("schema")], meter)
    replies = await score_cases(classifier, cases, glossary={}, timeout_seconds=5, meter=meter)
    assert [(r.case_id, r.failure, r.detail) for r in replies] == [("a", None, ""), ("b", "schema", "schema")]
    assert replies[0].scores is not None and replies[1].scores is None
    assert classifier.asked[1] == ("how many short releases today?", ("s1",))


@pytest.mark.asyncio
async def test_collecting_stops_when_the_money_is_spent():
    meter = _meter(limit_usd=0.015)  # each call costs 0.01
    cases = [_case(id=name) for name in "abcd"]
    classifier = _ScriptedClassifier([_scores()] * 4, meter)
    replies = await score_cases(classifier, cases, glossary={}, timeout_seconds=5, meter=meter)
    assert [r.case_id for r in replies] == ["a", "b"]


def test_replies_survive_a_round_trip_through_a_file_and_pair_with_their_cases():
    cases = [_case(id="a", subjects=["shorts"], focus="shorts"), _case(id="b"), _case(id="c")]
    replies = [
        Reply("a", _scores(shortlist=("s1",), focus={"s1": 0.9, "standalone": 0.1}), None),
        Reply("b", None, "timeout"),
    ]
    loaded = replies_from_json(replies_to_json(replies), cases)
    assert loaded == replies
    pairs = scored_pairs(cases, loaded)
    assert [(case.id, scores is None) for case, scores in pairs] == [("a", False), ("b", True)]


# ── the golden questions per model and per route table ──────────────────────

from app.agent.contracts import ModelSettings, RunBudgets, RunSettings  # noqa: E402
from app.agent.evals.overrides import run_settings_with  # noqa: E402


def _base_settings() -> RunSettings:
    model = ModelSettings(name="ollama:base", ollama_base_url="", think=False, context_tokens=8000,
                          bedrock_region="eu-west-2", max_tokens=4000,
                          fallback_models=("ollama:spare",), gate_model="ollama:gate")
    return RunSettings(model=model, budgets=RunBudgets(max_iterations=8, run_timeout_seconds=60),
                       public_base_url="")


def test_naming_a_model_measures_that_model_alone():
    settings = run_settings_with(_base_settings(), model="bedrock_converse:candidate", routes="")
    assert settings.model.name == "bedrock_converse:candidate"
    assert settings.model.fallback_models == () and settings.model.gate_model == ""
    assert settings.budgets == _base_settings().budgets


def test_naming_a_route_table_replaces_the_configured_one():
    routes = '{"ask.answer": {"fast": ["bedrock_converse:a"], "strong": ["bedrock_converse:b"]}}'
    settings = run_settings_with(_base_settings(), model="", routes=routes)
    assert settings.routes["ask.answer"]["fast"] == ("bedrock_converse:a",)
    assert settings.model.name == "ollama:base"


def test_naming_nothing_keeps_the_settings_as_they_are():
    assert run_settings_with(_base_settings(), model="", routes="") == _base_settings()


def test_a_malformed_route_table_is_refused():
    with pytest.raises(ValueError, match="ANALYTICS_AGENT_ROUTES"):
        run_settings_with(_base_settings(), model="", routes="{not json")
