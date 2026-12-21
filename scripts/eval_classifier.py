"""Measure one model as the intent classifier, on the labelled cases (docs/agent-release-evals.md).

    PYTHONPATH=. .venv/bin/python scripts/eval_classifier.py \
        --model bedrock_converse:<model id> --replies /tmp/replies.json --max-usd 1 \
        --price-in 1 --price-out 5

Asks the model to score every case of tests/evals/classifier.yaml (one small call each), keeps
the replies in the `--replies` file, tunes the thresholds on the `tune` split and reports the
errors on the `test` split, before and after tuning. The last lines say whether the release
limits are met and print the tuned thresholds. Run it again with `--reuse` to tune and report
from the kept replies without calling the model. `--probe` asks one case only, to see that a
model accepts the forced form before a whole run is paid for.

The spend limit uses the prices given on the command line; give the model's real prices, or
leave the defaults, which are set high on purpose so an unknown price cannot overspend.
A direct Anthropic model ("anthropic:<id>") reads ANTHROPIC_API_KEY and, when the key is not
tied to one workspace, ANTHROPIC_WORKSPACE_ID from the environment.
Exit code 1 when a release limit is missed.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import statistics
import sys
from dataclasses import asdict
from pathlib import Path

from app.agent.contracts import ModelPrice, ModelSettings, ResilienceSettings
from app.agent.evals.cases import CaseSet, load_cases
from app.agent.evals.collecting import (
    Reply,
    SpendMeter,
    replies_from_json,
    replies_to_json,
    score_cases,
    scored_pairs,
)
from app.agent.evals.grading import gate_misses, grades_for, summarise
from app.agent.evals.tuning import tune
from app.agent.intent.classifier import INSTRUCTIONS_VERSION, QuestionClassifier
from app.agent.intent.decision import Thresholds
from app.agent.intent.threshold_table import format_thresholds
from app.agent.router.router import ModelRouter
from app.agent.runtime.grounded import make_model

CASES = Path(__file__).resolve().parents[1] / "tests" / "evals" / "classifier.yaml"
REPORTED = (
    "failures", "scope_right", "wrongly_stopped", "work_right", "under_routed", "over_routed",
    "missed_capability", "focus_right", "wrong_carryover", "unneeded_question", "missed_question",
    "false_unsupported", "missed_unsupported",
)


async def collect(args: argparse.Namespace, case_set: CaseSet, meter: SpendMeter) -> list[Reply]:
    """The model's replies for the cases, every provider call heard by the meter.

    (--probe) -> one reply ; (otherwise) -> one per case until the cases or the money run out
    """
    settings = ModelSettings(
        name=args.model, ollama_base_url=args.ollama_base_url, think=False,
        context_tokens=4000, bedrock_region=args.region, max_tokens=600,
        anthropic_workspace_id=os.environ.get("ANTHROPIC_WORKSPACE_ID", ""),
    )
    model = ModelRouter().guarded(
        make_model(settings), args.model, timeout_seconds=args.timeout,
        resilience=ResilienceSettings(), on_call=meter.record,
    )
    cases = case_set.cases[:1] if args.probe else case_set.cases
    return await score_cases(
        QuestionClassifier(model), cases, glossary=case_set.glossary,
        timeout_seconds=args.timeout, meter=meter,
    )


def report(title: str, summary: dict) -> None:
    """One block of lines: each error with the number of cases it was measured on."""
    print(f"{title} ({summary['cases']} cases)")
    for name in REPORTED:
        share = summary[name]
        rate = "n/a" if share["rate"] is None else f"{share['rate']:.1%}"
        print(f"  {name:<20} {share['count']:>3} of {share['of']:<3} {rate}")
    print(f"  {'tool groups offered':<20} {summary['offered_capabilities']['mean']} per question")


def main(args: argparse.Namespace) -> int:
    case_set = load_cases(args.cases, subject_format=args.subject_format)
    replies_file = Path(args.replies)
    # Step 1: Ask the model, or read what it said last time, so that tuning can be repeated
    # without paying for the same answers again.
    if args.reuse:
        replies = replies_from_json(replies_file.read_text(), case_set.cases)
    else:
        meter = SpendMeter(ModelPrice(args.price_in, args.price_out), args.max_usd)
        replies = asyncio.run(collect(args, case_set, meter))
        if not args.probe:
            replies_file.write_text(replies_to_json(replies))
        times = sorted(meter.latencies_ms) or [0]
        print(
            f"asked {len(replies)} of {len(case_set.cases)} cases: {meter.calls} calls, "
            f"{meter.input_tokens} input and {meter.output_tokens} output tokens, "
            f"at most {meter.spent_usd:.3f} USD, median {statistics.median(times):.0f} ms, "
            f"slowest {times[-1]} ms"
        )
        for reply in replies:
            if reply.failure:
                print(f"  failed {reply.case_id}: {reply.detail or reply.failure}")
        if args.probe:
            print("probe:", "the form came back" if replies and replies[0].scores else "no form")
            return 0 if replies and replies[0].scores else 1
        if len(replies) < len(case_set.cases):
            print("stopped at the spend limit; the report below covers the cases asked")
    # Step 2: Tune on one half and judge on the other, otherwise the thresholds would be
    # marked on the very cases they were fitted to.
    version = f"{args.model.partition(':')[2]}/instructions-{INSTRUCTIONS_VERSION}/1"
    tuned = tune(scored_pairs(case_set.of_split("tune"), replies), version=version)
    test = scored_pairs(case_set.of_split("test"), replies)
    report("test split, untuned thresholds", summarise(grades_for(test, Thresholds())))
    tuned_summary = summarise(grades_for(test, tuned))
    report("test split, tuned thresholds", tuned_summary)
    if args.show_errors:
        for grade in grades_for(test, tuned):
            wrong = [name for name, value in asdict(grade).items()
                     if value is True and name in ERROR_FLAGS]
            if wrong:
                print(f"  {grade.case_id}: {', '.join(wrong)}")
    print("thresholds:", asdict(tuned))
    print("as a setting:", format_thresholds(args.model, tuned))
    misses = gate_misses(tuned_summary)
    for miss in misses:
        print("LIMIT MISSED", miss)
    print("release limits:", "missed" if misses else "met")
    return 1 if misses else 0


ERROR_FLAGS = frozenset({
    "is_failure", "is_wrongly_stopped", "is_under_routed", "is_over_routed",
    "has_missed_capability", "is_wrong_carryover", "is_unneeded_question", "is_missed_question",
    "is_false_unsupported", "is_missed_unsupported",
})

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--model", required=True, help="the model string, e.g. bedrock_converse:<id>")
    parser.add_argument("--replies", required=True, help="the file the replies are kept in")
    parser.add_argument("--cases", default=str(CASES))
    parser.add_argument("--region", default="eu-west-2", help="the Bedrock region")
    parser.add_argument("--ollama-base-url", default="http://localhost:11434")
    parser.add_argument("--timeout", type=float, default=20.0, help="seconds per call")
    parser.add_argument("--max-usd", type=float, default=1.0, help="stop asking at this spend")
    parser.add_argument("--price-in", type=float, default=15.0, help="USD per million input tokens")
    parser.add_argument("--price-out", type=float, default=75.0, help="USD per million output tokens")
    parser.add_argument("--subject-format", choices=("sentences", "fields"), default="sentences",
                        help="how earlier subjects are shown: 'fields' is what production sends")
    parser.add_argument("--reuse", action="store_true", help="report from the kept replies")
    parser.add_argument("--probe", action="store_true", help="ask one case only")
    parser.add_argument("--show-errors", action="store_true", help="list each wrong test case")
    sys.exit(main(parser.parse_args()))
