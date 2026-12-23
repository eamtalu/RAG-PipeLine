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
    # sixth review: a refusal is shown as the refusal however the draft is worded
    answer, is_withheld = governed_answer("I could not find it.", refused)
    assert is_withheld and answer.startswith("That figure is not available")


def test_review5_the_two_normalisations_agree():
    from app.agent.intent.glossary import _plain
    from app.services.business_dictionary.metrics import normalise

    for words in ("Taux de Conformité", "fill-rate", "kpi_042", "  Units   short "):
        assert normalise(words) == _plain(words)


# ---- Codex's sixth review of step M, 22 Dec 2026 ----

def _served(day: str, value: float) -> dict:
    import json

    return {"tool": "get_metric", "args": {"metric": "fill rate", "start": day, "end": day},
            "result": json.dumps({"metric": {"key": "fill_rate", "name": "Fill rate", "version": 1,
                                             "unit": "share"},
                                  "value": value, "site": "BRI",
                                  "window": {"from": day, "to": day, "timezone": "Europe/London"},
                                  "source": {"key": "wms", "mapping_version": 1, "rule": "p1"},
                                  "is_complete": True, "evidence": {}})}


def _refused(day: str) -> dict:
    return {"tool": "get_metric", "args": {"metric": "fill rate", "start": day, "end": day},
            "result": '{"error": "metric not available: no_coverage", "unsupported": '
                      '"no_coverage", "detail": "x"}'}


def test_review6_the_answer_is_written_from_the_results_never_from_the_draft():
    from app.agent.runtime.governed import governed_answer

    # a result for the 20th cannot be reported as the 21st, and a refused 21st stays refused
    answer, _ = governed_answer("Fill rate on 21 Dec was 91.2%.",
                                [_served("2026-12-20", 0.912), _refused("2026-12-21")])
    assert "Fill rate at BRI, 2026-12-20: 91.2%" in answer
    assert "One request was not available: no published source covers" in answer
    assert "21 Dec was 91.2%" not in answer
    # the draft's own figure never replaces the result's
    answer, _ = governed_answer("Fill rate was 99.9%.", [_served("2026-12-21", 0.912)])
    assert "91.2%" in answer and "99.9%" not in answer
    # a refusal stays a refusal however the draft is worded
    answer, is_withheld = governed_answer("There were zero short lines.", [_refused("2026-12-21")])
    assert is_withheld and "zero" not in answer and "not available" in answer


def test_review6_punctuation_and_decomposed_accents_match_on_both_sides():
    import unicodedata

    from app.agent.intent.glossary import _plain
    from app.services.business_dictionary.metrics import normalise

    decomposed = unicodedata.normalize("NFD", "réserve")
    assert names_a_published_word("what was fill rate (units) today?",
                                  {"metrics": ("fill rate (units)",)})
    assert names_a_published_word(f"la {decomposed} à Brighton", {"metrics": ("réserve",)})
    for words in ("fill rate (units)", decomposed, "Taux de Conformité!"):
        assert normalise(words) == _plain(words)


# ---- Codex's seventh review of step M, 22 Dec 2026 ----

def test_review7_no_metric_read_always_gives_the_fixed_reply():
    from app.agent.runtime.governed import NOT_READ, governed_answer

    assert governed_answer("There were zero short lines.", []) == (NOT_READ, True)


def test_review7_large_counts_are_exact():
    from app.agent.runtime.governed import _value

    assert _value(1234567, "lines") == "1,234,567"
    assert _value(1234567.0, "units") == "1,234,567"
    assert _value(12.5, "units") == "12.5"


# ---- Codex's eighth review of step M, 22 Dec 2026 ----

def test_review8_a_refusal_never_echoes_the_models_arguments():
    from app.agent.runtime.governed import governed_answer

    planted = {"tool": "get_metric",
               "args": {"metric": "fill rate", "start": "yesterday (99.9% estimate)",
                        "end": "yesterday"},
               "result": '{"error": "bad window", "unsupported": "bad_window", "detail": "x"}'}
    answer, _ = governed_answer("", [_served("2026-12-21", 0.912), planted])
    assert "91.2%" in answer and "99.9" not in answer and "estimate" not in answer
    assert "One request was not available: the period must be whole days" in answer


def test_review8_a_card_without_a_metric_read_earns_the_nudge():
    from app.agent.runtime.grounded import _is_untried
    from tests.test_cannot_yet_dictionary_chunk413 import _lookup  # noqa: F401
    from app.agent.orchestration.run_plan import tool_plan_of
    from types import SimpleNamespace

    spec = plan_run(_lookup(), is_presentation_on=True, names_published_metric=True)
    request = SimpleNamespace(tool_plan=tool_plan_of(spec))
    card_only = {"trace": [{"tool": "show_kpis", "input": {}, "result": "{}"}], "answer": "x"}
    assert _is_untried(request, card_only)


def test_review9_failed_calls_are_counted_before_reasons_are_merged():
    from app.agent.runtime.governed import governed_answer

    answer, _ = governed_answer("", [_served("2026-12-20", 0.912), _refused("2026-12-21"),
                                     _refused("2026-12-22")])
    assert "2 requests were not available: no published source covers" in answer


def test_review9_the_metric_nudge_names_the_missing_tool():
    from app.agent.runtime.grounded import METRIC_NUDGE

    assert "get_metric" in METRIC_NUDGE and "without calling any tool" not in METRIC_NUDGE


def test_chunk414_the_answer_names_its_adapter_version_and_freshness():
    import json

    from app.agent.runtime.governed import governed_answer

    call = _served("2026-12-21", 0.912)
    out = json.loads(call["result"])
    out["source"].update(adapter="vendor_api:pick_lines", adapter_version="pick_lines.1",
                         fresh_at="2026-12-22T06:00:00+00:00")
    answer, _ = governed_answer("", [{**call, "result": json.dumps(out)}])
    assert "read by vendor_api:pick_lines pick_lines.1" in answer
    assert "data as of 2026-12-22 06:00 UTC" in answer


def test_n1_a_source_without_a_watermark_says_when_it_was_read_never_data_as_of():
    import json

    from app.agent.runtime.governed import REASONS, governed_answer

    call = _served("2026-12-21", 0.912)
    out = json.loads(call["result"])
    out["source"].update(adapter="report_builder:fill_rate", adapter_version="fill_rate.1",
                         fresh_at=None, read_at="2026-12-22T12:00:00+00:00")
    answer, _ = governed_answer("", [{**call, "result": json.dumps(out)}])
    assert "read at 2026-12-22 12:00 UTC" in answer and "data as of" not in answer
    assert REASONS["future_window"] == "that period has not started yet"
