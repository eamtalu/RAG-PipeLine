# Release evals for the intent classifier

A model is not trusted with routing until it has been measured.
This document says how a classifier model is measured, what it must reach, and what the first measurement on 21 December 2026 found.
The code is in `app/agent/evals/`, the labelled questions in `tests/evals/classifier.yaml`, the script is `scripts/eval_classifier.py`.

## The labelled questions

`tests/evals/classifier.yaml` holds 132 messages, each with the label a person gave it.
Every question, site, item, route and device in the file is invented.
Nothing is copied from a customer's conversations: a failure seen at a customer is written again in new words with invented data before it is added.

A case has these fields.

| field | meaning |
| --- | --- |
| `id`, `split` | the case's name, and `tune` or `test` |
| `q` | the message |
| `subjects` | the saved subjects on offer, by their name in the file's library |
| `scope` | in_scope, meta or out_of_scope |
| `work` | lookup, analysis, diagnosis or action |
| `needs` | the tool groups the answer cannot do without |
| `focus` | a subject's name, `standalone` (the default) or `ambiguous` |
| `unsupported` | true when the message is about the warehouse but asks for something no tool group can do |

The model is shown neutral subject ids (`s1`, `s2`, ...) in the order the case lists them, so a subject's name in the file cannot give the answer away.
A malformed case is refused with its id when the file is loaded (`app/agent/evals/cases.py`).

The two splits hold 66 cases each and cover the same kinds of message.
The thresholds are chosen on `tune` and judged on `test`, so they are never marked on the cases they were fitted to.

## The errors that are counted

`grade` (`app/agent/evals/grading.py`) compares one decision with its label.
`summarise` adds the errors up, each with the number of cases it was measured on.

| error | meaning | example |
| --- | --- | --- |
| `failures` | the reply could not be used | the model answers in prose instead of the form |
| `wrongly_stopped` | a warehouse question was declined or taken for a greeting | "cancel my 3pm reminder" declined as off topic |
| `under_routed` | the work was sent to a weaker tier than it needs | "why did route 14 leave late?" taken for a lookup and sent to the fast tier |
| `over_routed` | the work was sent to a stronger tier than it needs | "has route 14 left yet?" sent to the strong tier |
| `missed_capability` | a tool group the answer needs was left out | a question about a failed call offered no log tools |
| `wrong_carryover` | the wrong earlier subject was carried into the question | "and yesterday?" attached to the London figures when the person meant Brighton |
| `unneeded_question` | the person was asked which subject they meant when it was clear | |
| `missed_question` | the person was not asked when two subjects fitted equally | |
| `false_unsupported`, `missed_unsupported` | the "I cannot do that yet" flag raised wrongly, or not raised | "print the labels for release 540551" not flagged |

Work, tools and focus are judged only when both the label and the decision say the message is to be answered.
A declined message never reaches a model, a tool or a subject, so it is counted once, as `wrongly_stopped`.

The tier each kind of work needs is one table, `app/agent/orchestration/tiers.py`: lookup fast, analysis standard, diagnosis strong, action standard, unknown strong.

## The release limits

`gate_misses` names every limit a summary fails.
Routing may be switched on only when it returns nothing for the `test` split.

| error | limit |
| --- | --- |
| `failures` | under 2% |
| `wrongly_stopped` | under 2% |
| `under_routed` | under 2% |
| `missed_capability` | under 2% |
| `wrong_carryover` | under 2% |

A limit measured on no case is a miss, so nothing unmeasured can pass.
With about 50 cases per error in the `test` split, "under 2%" means no error at all.
That is a small sample: it can show that a model is unfit, and it cannot prove that a model is safe.
The larger sample comes from shadow mode on the development server before switch-on.

`over_routed`, the two question errors and the unsupported flag have no limit.
They cost money or one extra message, never a wrong answer, and they are reported so the cost is known.

## Tuning the thresholds

A 0.8 from one model does not mean a 0.8 from another, so every model gets its own thresholds (`app/agent/evals/tuning.py`).
`tune` chooses them in five groups: scope, work, tool groups, the unsupported flag, focus.
Each group tries a short list of values, most careful first, and keeps the one with the fewest harmful errors on the `tune` split.
Among equals the careful value wins, so a threshold is relaxed only when the tuning cases show that it costs nothing.

Example: a model says "lookup" at 0.65 for what is really a diagnosis, and at 0.85 when it is right.
The lookup threshold becomes 0.8: the weak guess goes to the strong tier as `unknown`, the sure one stays on the fast tier.

Example: with no cases to learn from, every threshold takes its most careful value, and every question goes to the strong tier.

## Running it

```
PYTHONPATH=. .venv/bin/python scripts/eval_classifier.py \
    --model bedrock_converse:<model id> --replies <file> \
    --max-usd 1 --price-in <USD per million> --price-out <USD per million>
```

- `--probe` asks one case only, to see that a model accepts the form before a whole run is paid for.
- `--reuse` tunes and reports from the kept replies without calling the model.
- `--show-errors` lists each wrong case of the `test` split.
- The run stops asking when the spend reaches `--max-usd`; the default prices are set high on purpose.
- The exit code is 1 when a release limit is missed.

The golden questions can be asked of one candidate, without editing the environment:

```
PYTHONPATH=. .venv/bin/python scripts/golden_questions.py --profile analytics --tenant golden \
    --plant --model bedrock_converse:<model id>
PYTHONPATH=. .venv/bin/python scripts/golden_questions.py --profile analytics --tenant golden \
    --plant --routes '{"ask.answer": {"fast": ["..."], "strong": ["..."]}}'
```

`--model` asks that model alone, with no fallback and no separate gate model, so a failing candidate is not answered for by another model.

## What the first requests to real models found

Three things were wrong before any model could be judged.
Each is fixed and pinned by a test (`tests/test_agent_real_model_fixes_chunk375.py`, `tests/test_agent_intent_chunk373.py`).

- The newest Claude models on Bedrock refuse a request that sets `temperature`.
  The Bedrock adapter always sent `temperature: 0`, so none of them could answer at all.
  The adapter now leaves it out for the model ids in `FIXED_SAMPLING_MODELS` (`app/agent/router/providers.py`).
- Qwen on Bedrock cannot be forced to call one tool.
  The classifier now offers the form as the only tool and asks for it when forcing is refused.
- The form was refused for honest replies.
  For "hello" a model scores every kind of work at 0, and the check demanded that the kinds add up to 1.
  With the first form, between 15% and 85% of the replies were refused, depending on the model.
  The check now accepts a choice that adds up to less than 1, and the form holds five groups of numbers.

## Results, 21 December 2026

Four models on Bedrock, the `test` split (66 cases), thresholds tuned per model on the `tune` split, instructions version 3.

| | Claude Haiku 5.5 | Qwen3 32B | Qwen3 235B | Nova 2 Lite |
| --- | --- | --- | --- | --- |
| failures | 0 of 66 | 1 of 66 | 0 of 66 | 3 of 66 |
| wrongly stopped | 0 of 55 | 0 of 55 | 4 of 55 | 8 of 52 |
| under-routed | 0 of 51 | 2 of 51 | 4 of 50 | 4 of 44 |
| missed capability | 0 of 48 | 2 of 48 | 2 of 47 | 3 of 42 |
| wrong carryover | 0 of 55 | 1 of 55 | 3 of 51 | 1 of 44 |
| release limits | met | missed | missed | missed |
| over-routed | 19 of 51 | 10 of 51 | 4 of 50 | 8 of 44 |
| missed question | 0 of 5 | 1 of 5 | 3 of 5 | 1 of 4 |
| median time per call | 1.2 s | 0.5 s | 1.0 s | 1.0 s |

Claude Haiku 5.5 is the only model that meets the limits.
Its tuned thresholds: out_of_scope 0.9, meta 0.8, work lookup 0.9, analysis 0.5, diagnosis 0.5, action 0.7, capability_exclude 0.3, focus_margin 0.3, focus_min 0.7, has_reference 0.4, unsupported 0.9.

As a setting (chunk 378), with the model string of the server's own route:

```
AGENT_CLASSIFIER_THRESHOLDS={"bedrock_converse:eu.anthropic.claude-haiku-5-5": {"version": "eu.anthropic.claude-haiku-5-5/instructions-3/1", "out_of_scope": 0.9, "meta": 0.8, "work": {"lookup": 0.9, "analysis": 0.5, "diagnosis": 0.5, "action": 0.7}, "capability_exclude": 0.3, "focus_margin": 0.3, "focus_min": 0.7, "has_reference": 0.4, "unsupported": 0.9}}
```

What the numbers mean.

- Tuning is what makes Haiku safe.
  With the untuned thresholds it under-routed 2 of 51 and carried the wrong subject in 2 of 55; tuned, both are 0.
- The price of that safety is over-routing: 19 of 51 questions go to a stronger tier than they need, against 5 of 51 untuned.
  Most are lookups the model scored below 0.9, which are answered by the strong tier.
  No answer is worse for it; the answers cost more.
- Qwen3 32B is twice as fast, and it under-routes even after tuning.
- Haiku 5.5 takes no `temperature`, so its scores are not exactly repeatable; a second run can differ by a case or two.
- A median of 1.2 seconds is added before every answer when the classifier is on.

Spend for all runs and probes: at most about 4.5 USD, counted with upper-bound prices.

## Golden questions per answer model, 21 December 2026

`scripts/golden_questions.py --model <candidate>` on the analytics profile (40 questions on the planted data), each model alone.
`--max-usd` stops a run at a spend, and `--cases a,b` asks only the named questions.

| model | asked | passed | input tokens per question | note |
| --- | --- | --- | --- | --- |
| Qwen3 235B (today's model) | 40 of 40 | 29 | 71,000 | 5 seconds per question |
| Claude Haiku 5.5 | 23 of 40 | 18 | 89,000 | stopped at its spend limit |
| Claude Sonnet 5.5 | 6 of the 11 Qwen missed | 2 | 105,000 | stopped at its spend limit |

What the numbers mean.

- On the first 23 questions Haiku 5.5 missed 5 and Qwen3 235B missed 6: no clear difference on this sample.
- Sonnet 5.5 answered two questions that Qwen got wrong ("today's deliveries" and "who are the pickers today", both as the expected table).
- Two questions (`invented_customers_are_withheld`, `figures_without_any_data_call_are_withheld`) fail for every real model.
  They expect a made-up figure to be withheld; a real model calls the tools and makes nothing up, so the run ends normally.
  They test the guard with a scripted model and say nothing about a real one.
- One question uses 70,000 to 105,000 input tokens, because the tool descriptions and the instructions are sent again on every step of the tool loop and nothing is cached.
  That, not the model's price per token, is what makes the stronger tiers expensive.
- The strong tier (Claude Opus 5.5) is not measured: one full run would cost more than the whole budget.

Spend for the golden runs: at most about 8.1 USD, counted with upper-bound prices.

## Not measured yet

- The mixed-topic follow-up with a real classifier. The acceptance test (`tests/test_agent_mixed_topic_acceptance_chunk387.py`) scripts the classifier, so it proves that the gateway carries the chosen subject, not that a real model chooses it. Cases `mixed-01` to `mixed-06` put the same scenario into the labelled set, with the subjects written as the field lines the classifier is really offered since chunk 380. They are not in the results above: the next paid run of `scripts/eval_classifier.py` measures them.
- Most subjects in the labelled set are still written as sentences, the way they looked before chunk 380. They should be rewritten as field lines before the thresholds are tuned again.

- The golden questions on every candidate in full, and on a whole route table: the budget covered one full run and two partial ones.
- The classifier on real conversations: shadow mode on the development server, after focus subjects exist.

## The classifier on the production subject format, 21 December 2026

Since chunk 380 the classifier is offered each earlier subject as a line of fields, not as a sentence.
The labelled cases now keep both forms of every subject (`subject_fields` in `tests/evals/classifier.yaml`), and `--subject-format fields` measures with the lines production sends.

Claude Haiku 5.5 on Bedrock, 138 cases, `test` split of 69, tuned on the `tune` split:

| | sentences (earlier run, 132 cases) | fields (this run) |
| --- | --- | --- |
| classifier failures | 0 | 1 of 69 |
| under-routed | 0 of 51 | 0 of 54 |
| over-routed | 19 of 51 | 13 of 54 |
| missed capability | 0 of 48 | 0 of 50 |
| focus right | 55 of 55 | 55 of 57 |
| wrong carryover | 0 of 55 | 0 of 57 |
| unneeded question | 0 of 55 | 2 of 57 |
| missed question | 0 of 5 | 0 of 6 |
| release limits | met | met |

- No follow-up was answered about the wrong subject in either format.
- With fields the classifier asks "which one?" twice where it need not: "going back to the handheld that was offline" against `search=H-07`, and "what did that call return exactly?" against `reqid=4471`. An extra question, never a wrong answer.
- The one failure is a reply that did not fit the form; with routing on that is the fixed request to rephrase.
- The thresholds tuned on this format differ from the earlier ones (`meta` 0.9 instead of 0.8, `lookup` 0.7 instead of 0.9), which is why fewer questions are over-routed. These are the ones to deploy:

```
AGENT_CLASSIFIER_THRESHOLDS={"bedrock_converse:eu.anthropic.claude-haiku-5-5": {"capability_exclude": 0.3, "focus_margin": 0.3, "focus_min": 0.7, "has_reference": 0.4, "meta": 0.9, "out_of_scope": 0.9, "unsupported": 0.9, "version": "eu.anthropic.claude-haiku-5-5/instructions-3/1", "work": {"action": 0.7, "analysis": 0.5, "diagnosis": 0.5, "lookup": 0.7}}}
```

Spend: at most 0.85 USD at 2 and 10 USD per million tokens.

## Before routing is switched on: the telemetry coverage check

`scripts/check_telemetry_coverage.py <customer> --days N` is read-only and reads ids, outcomes, model-call purposes and event kinds, never a question or an answer.
It is run over the window of the development smoke test (`docs/agent-dev-smoke-test.md`), which replaced the shadow observation period (owner, 22 December 2026).
It passes when every request of the window has a usage event with a known outcome, and every run that called the classifier has its scores, or a recorded classifier failure, on its trace (`app/services/agent_usage/coverage.py`).

- A request is an answered Teams job or anything a trace knows of.
- Two attempts of one request are one request and two runs.
- An empty window is not called complete: nothing was proven.
- It names up to 20 ids of each kind that is missing.

## Two failures from the dev smoke test, 22 December 2026 (chunk 403)

**A standalone question carried an old subject.**
After "which items were short yesterday?", the question "was route 14 late yesterday?" was handed the stock subject.
The classifier said the question does not point back (`has_reference` 0.10) and still scored the stock subject 0.85; the decision carried the high score.
Now, when a question does not point back and names a thing by its label and a value that the subject does not hold ("route 14", "request 5581590"), it stands alone (`app/agent/intent/topic_switch.py`, used in `decision.decide`).
A question that points back keeps its subject, also when it names another value ("and route 15?"), and two subjects that cannot be told apart are still asked about.
The eval grades with the same rule: `decide` is given the case's question and subjects.

Labelled cases added in invented wording: `switch-01` to `switch-06` (a named new thing, one earlier subject on offer), `follow-01` to `follow-04` (genuine follow-ups), `ask-11`, `ask-12` (two subjects, nothing to tell them apart).

Claude Haiku 5.5 on the direct route, 150 cases, graded with the thresholds deployed on dev:

| | old rule | new rule |
| --- | --- | --- |
| wrong carryover, test half | 0 of 64 | 0 of 64 |
| wrong carryover, tune half | 2 of 64 | 1 of 64 |
| missed question, test half | 0 of 7 | 0 of 7 |
| release limits | missed on the tune half | met on both halves |

`switch-05` reproduced the dev failure (subject 0.80, `has_reference` 0.10): the old rule carried it, the new rule does not.
Re-tuning on the new cases chose a looser `focus_min` (0.6 instead of 0.7), which carried three wrong subjects on the test half; the deployed thresholds stay, because a weak leader should be asked about, not carried.
Spend: at most 0.046 USD at list prices.

**A supported question was given up on without a tool call.**
"is the stock shorted today" was routed to the fast tier with the analytics tools, and the answer model replied "I could not get that." without calling anything.
The profile allows that sentence only after a data call failed.
Now a planned run whose tools read data, and whose draft called no tool at all, is drafted once more with a nudge to call the tool first (`_is_untried` in `app/agent/runtime/grounded.py`, recorded as the trace event `retry: untried`); a second untried draft is kept as the honest answer.
A golden question covers it: `a_loosely_worded_shorts_question_still_reads_the_data`.
Three real runs of the question through the dev route table on synthetic data all read the data first; the give-up did not repeat, so the nudge is proven by the scripted tests.

## A bare follow-up carried to an older subject, 22 December 2026 (chunk 406)

**What happened on dev.**
A person asked "which items were short yesterday?", then about one route, then "and the day before?".
The classifier scored the older short-items subject 0.75 and the route, asked a minute later, 0.10, so the short items were carried without asking.
It did the same twice in a row, in two separate conversations.

**Root cause.**
The question names nothing and only says when, so the model has to guess which subject it continues.
It prefers the older, larger subject over the one asked last, and no rule in code looked at which subject was the latest.
Asked six times through the direct route with subject lines shaped exactly like dev's (values invented, cases `day-05` and `day-06`), Claude Haiku 5.5 preferred the older subject every time (0.5 to 0.6 against 0.2 to 0.3).
Those calls did not reach dev's 0.75, so the deployed thresholds already ask there; the unit test `tests/test_agent_older_subject_card_chunk406.py` replays dev's exact scores.

**The rule (owner, Q1 a).**
A follow-up that points back and consists only of joining words and words that say when ("and the day before?", "what about yesterday?") is asked about when it would be carried to a subject that is not the latest one (`app/agent/intent/bare_follow_up.py`, used in `decision.decide`).
Carried to the latest subject, it is carried as before.
A follow-up that names what it means ("back to the short releases", "that route") keeps the model's choice.
The shortlist marks the latest subject (`SubjectOption.is_latest`); the model never sees that mark.
The decision records the rule in the trace (`focus ... by rule older_subject`).
The eval marks the latest subject from the ages in the field lines, as production does; the sentence format has no ages, so the rule stays out there.

**Measured.**
Last night's 128 scored cases, graded again with the new code without calling a model: no result changed (wrong carryover 0 of 64 and 1 of 64, missed questions 0 of 7 and 1 of 8, as before).
New labelled cases in invented wording: `day-01` to `day-06`.
Spend: at most 0.004 USD at list prices.

**The card's labels (owner, Q2 a).**
The card showed raw filters: "Shortfall<0, shortfall<0, picked>0 by item number, lookup:item description.ItemDescription on yesterday, BRI, 1 min ago".
Labels are now words built from the subject's fields (`app/agent/context/subject_labels.py`): "Short items, partly picked - yesterday", "Route 14 - 17 Dec".
See `docs/agent-conversation-memory.md` for the rules.
