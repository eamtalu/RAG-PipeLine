"""Review of step M: "I can't do that yet" only after the dictionary has no published metric for it.

The classifier may score a question as unsupported; when the question names a published metric
word from the request's glossary, the run goes ahead instead of the fixed refusal (plan C10).
"""

from app.agent.intent.decision import IntentResult
from app.agent.intent.glossary import names_a_published_word
from app.agent.orchestration.run_plan import ANSWER, CANNOT_YET, plan_run


def _unsupported() -> IntentResult:
    return IntentResult(scope="in_scope", work="unknown", capabilities=frozenset({"analytics"}),
                        focus="standalone", is_unsupported_candidate=True)


def test_an_unsupported_vote_still_refuses_when_no_published_word_is_named():
    assert plan_run(_unsupported(), is_presentation_on=False).outcome == CANNOT_YET


def test_a_question_naming_a_published_metric_is_answered_not_refused():
    spec = plan_run(_unsupported(), is_presentation_on=False, names_published_metric=True)
    assert spec.outcome == ANSWER and "analytics" in spec.tool_groups


def test_published_words_are_matched_as_whole_words_in_the_question():
    glossary = {"metrics": ("Fill rate", "lines in full")}
    assert names_a_published_word("What was the FILL-RATE at Brighton?", glossary)
    assert not names_a_published_word("refill rates of the printers", glossary)
    assert not names_a_published_word("fill rate?", {})


def test_review3_a_metric_id_in_the_question_counts_as_its_published_word():
    assert names_a_published_word("show kpi_042 for Brighton", {"metrics": ("kpi_042",)})
    assert names_a_published_word("show KPI-042 for Brighton", {"metrics": ("kpi_042",)})


# ---- Codex's fourth review of step M, 22 Dec 2026 ----

def _lookup() -> IntentResult:
    return IntentResult(scope="in_scope", work="lookup", capabilities=frozenset({"analytics"}),
                        focus="standalone")


def test_review4_a_question_naming_a_covered_metric_is_offered_get_metric_alone():
    from app.agent.orchestration.run_plan import METRICS_TOOL, tool_plan_of

    spec = plan_run(_lookup(), is_presentation_on=True, names_published_metric=True)
    assert spec.command_tool == METRICS_TOOL == "get_metric"
    assert spec.tool_groups <= {"analytics", "presentation"} and "logs" not in spec.tool_groups
    plan = tool_plan_of(spec)
    assert plan.command_tool == "get_metric"


def test_review4_an_ad_hoc_question_keeps_every_read_tool():
    spec = plan_run(_lookup(), is_presentation_on=True)
    assert spec.command_tool is None and "analytics" in spec.tool_groups


def test_review4_the_registry_shows_only_get_metric_from_analytics_for_such_a_plan():
    from app.agent.orchestration.run_plan import tool_plan_of
    from app.agent.profiles import load_profile
    from app.services.analytics_agent.metric_tools import GET_METRIC
    from tests.agent_helpers import tool_registry

    spec = plan_run(_lookup(), is_presentation_on=True, names_published_metric=True)
    offered = tool_registry().offered(load_profile("analytics").namespaces, tool_plan_of(spec))
    analytics = [s.name for s in offered if s.namespace == "analytics"]
    assert analytics == [GET_METRIC]
    assert not any(s.namespace == "logs" for s in offered)


def test_review4_accented_words_match_on_both_sides():
    glossary = {"metrics": ("taux de conformité",)}
    assert names_a_published_word("Quel est le taux de conformité à Brighton ?", glossary)
    assert names_a_published_word("quel est le TAUX DE CONFORMITE", glossary)


# ---- Codex's fifth review of step M, 22 Dec 2026 ----

def test_review5_a_governed_answer_without_a_successful_metric_shows_the_refusal():
    from app.agent.runtime.governed import governed_answer

    refused = [{"tool": "get_metric", "result": '{"error": "metric not available: no_coverage",'
                ' "unsupported": "no_coverage", "detail": "no published mapping covers BRI"}'}]
    answer, is_withheld = governed_answer("Fill rate was 91.2%.", refused)
    assert is_withheld and "91.2" not in answer
    assert answer.startswith("That figure is not available")
    served = [{"tool": "get_metric", "result": '{"value": 0.912, "metric": {"key": "fill_rate"}}'}]
    assert governed_answer("Fill rate was 91.2%.", served) == ("Fill rate was 91.2%.", False)
    assert governed_answer("I could not find it.", refused) == ("I could not find it.", False)


def test_review5_the_two_normalisations_agree():
    from app.agent.intent.glossary import _plain
    from app.services.business_dictionary.metrics import normalise

    for words in ("Taux de Conformité", "fill-rate", "kpi_042", "  Units   short "):
        assert normalise(words) == _plain(words)
