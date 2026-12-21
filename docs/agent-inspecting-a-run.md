# Inspecting one run, from the question to the answer

Every agent run leaves one row in `agent_traces`.
Since chunk 392 that row also says how a routed question was classified, planned and given its context.
This document shows how to read one run on a development or test server.

## Development and test data only

The viewer reads questions and answers, so it refuses a live customer space (`app/services/agent_traces/guard.py`).
`list`, `findings` and `show` all check the space the run belongs to; a trace id alone is not enough, so a known id cannot be used to read a live customer's question.
It exits with code 2 and prints why, and nothing of the run.

- A test space and a disposable space can be read.
- A live space is refused, unless the server's own environment file sets `AGENT_TRACE_REVIEW_LIVE_SPACES=true`. That is for a server whose live spaces are development copies. A customer's installation never sets it.
- There is no flag on the command line that lifts the refusal.

Looking into a real customer's question is not part of normal work: if it is ever needed, it is a separate, explicitly authorized and audited look-up, not this viewer.

## The commands

Run them on the server, in the backend folder, with the server's own Python environment.

```
PYTHONPATH=. venv/bin/python scripts/trace_review.py list <customer> --days 1
PYTHONPATH=. venv/bin/python scripts/trace_review.py show <trace id>
PYTHONPATH=. venv/bin/python scripts/trace_review.py show <trace id> --json
PYTHONPATH=. venv/bin/python scripts/trace_review.py findings <customer> --days 7
```

- `list` prints one line per run, newest first: when, who, how it ended. `--user`, `--role`, `--stop` and `--tool` narrow it.
- `show` prints one run as a timeline. The trace id is the first word of a `list` line.
- `show --json` prints everything that is stored, including the classifier's raw scores.
- `findings` ranks what went wrong over a window: repeated calls, timeouts, withheld figures.

The script only reads. It changes nothing.

## Reading a timeline

A routed run (`AGENT_CLASSIFIER_MODE=on`) of the follow-up "and the day before?":

```
run t1 | 2026-12-21 10:00 | u-7 supervisor | ask | end_turn in 1 round, 2100 ms
question: and the day before?
  +950 model round 1 bedrock_converse:haiku 900 ms ok in=1700 out=250 for ask.classify
  +960 classifier: in_scope, work lookup, tools analytics, focus s7 (bedrock_converse:haiku, thresholds haiku/1, instructions 3)
  +961 plan: answer by analyst on the fast tier; tool groups analytics; subject s7
  +961     tools shown: aggregate_releases
  +961     earlier turns sent to the answer model: 0
  +961     tools withheld by permissions: propose_create_user
  +962 context: subject s7 chosen by the classifier: site=BRI | the person named: route=14 | 5 min ago
  +2000 model round 2 bedrock_converse:qwen 800 ms ok in=9000 out=60
answer: 14 the day before.
```

Read it top to bottom; the number after `+` is milliseconds since the run started.

| line | what it tells you |
| --- | --- |
| `run ...` | when, who asked and their role then, what started it, how it ended, how long it took |
| `question:` | the text the run was given, with secrets replaced |
| `model ... for ask.classify` | the classifier's own model call: which model, how long, the tokens |
| `classifier:` | what was decided: the scope, the kind of work, the tool groups wanted, the subject it refers to; and which model, thresholds and instructions decided it |
| `plan:` | what code made of it: the agent, the tier, the tool groups, the subject carried |
| `tools shown:` | the exact tools the answer model could see |
| `tools withheld by permissions:` | planned tools this person may not use, so the model never saw them |
| `earlier turns sent` | always 0 for a routed answer: it gets the chosen subject, not the conversation |
| `context:` | the one earlier subject the answer was given, as fields, and who chose it: the classifier, or the person on a card |
| `model round N` | each call of the answer model: which model answered, how long, the tokens |
| `tool ...` | each tool call: its arguments, how long, how many rows, which tables it read, which were closed to the asker |
| `model said:` | the model's own words before a tool call, when it gave any |
| `guard ...` | each check and its verdict |
| `withheld figures:` | figures the answer was not allowed to state |
| `answer:` | what the person got |

## What each outcome looks like

- A fixed reply has a `plan:` line that names the outcome and says no answer model is called, and no `model round` line after the classifier's. Outcomes: `decline`, `short_reply`, `cannot_yet`, `ask`, `no_permission`.
- A classifier that failed has `classifier failed: <reason>` (schema, bad_score, unknown_focus, timeout, provider_error, no_model) and no plan.
- A run with routing off or in shadow has no `plan:` line. In shadow it still has the `classifier:` line, which shows what would have been decided.
- A question answered by a rule before any model (a `/brief`, "what can I ask") has no trace at all; it has a usage record with the outcome `fixed_reply`.

## Questions this answers

- Which model answered? The `model round` lines; the one marked `for ask.classify` is the classifier.
- Why did it go to the strong tier? The `classifier:` line says the work; `unknown` and `diagnosis` go to the strong tier.
- Why did the answer not use a tool? `tools shown:` lists what it could see; `tools withheld` lists what the person's permissions removed.
- Did an earlier answer leak into this one? `earlier turns sent ... 0`, and `context:` shows the only earlier thing it was given.
- What did it cost? Tokens are on each model line; the usage record of the run has the cost (`docs/agent-usage-accounting.md`).

## What is and is not stored

The trace stores the question and the answer of its own run, redacted, and the tool calls.
The classifier, plan and context lines hold names and fields only: no earlier question, no earlier answer and no figure.
Traces are deleted after `AGENT_TRACE_RETENTION_DAYS`.
