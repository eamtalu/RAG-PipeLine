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
