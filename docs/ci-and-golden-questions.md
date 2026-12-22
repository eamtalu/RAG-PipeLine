# CI and the golden questions

Since 10 November 2026 (step 15 of `docs/esmart-agent-execution-plan.md`) every push to `main` and every pull request runs the whole backend suite on GitHub Actions, and the agent has a golden-question file per profile that runs in that pipeline with the scripted model and nightly against the real model.

## The pipeline (`.github/workflows/tests.yml`)

| job | when | what |
| --- | --- | --- |
| `suite 1/4` to `suite 4/4` | push to `main`, pull request, manual | the whole suite split by test file across four jobs, each with its own `pgvector/pgvector:pg17` service: Python 3.11, `pip install -r requirements.txt -r requirements-dev.txt`, `alembic upgrade head`, `pytest -q` with `CI_SHARD` and `CI_SHARDS=4` |
| `migration-check` | pull request | when a file under `alembic/versions/` or `app/persistence/models/` changed: `alembic upgrade head`, `downgrade` to the base branch's head, `upgrade head`; otherwise it passes at once |
| `tests` | after the shards and the migration check | passes only when every shard passed and, on a pull request, the migration check passed; the check keeps its old name |
| `fast-check` | pull request | early feedback only: the tests that import the changed code (`scripts/ci_fast_tests.py`) |
| `golden-nightly` | 03:00 UTC daily, manual | the same Postgres and install, then `scripts/golden_questions.py` for both profiles against the real model; skipped with a notice when the Bedrock secrets are not set |

### The split and the fast check (chunk 409, 22 Dec 2026)

The suite took about 15 minutes in one job, and each push to a pull request cancelled the run before it and started again.
It now runs as four jobs at the same time, so a run takes about a third as long, and every test still runs on every push.
`tests/ci_shards.py` gives each test file to one shard, largest first to the emptiest shard, so the shards hold about the same number of tests (1,297 or 1,298 each of 5,189 on 22 Dec 2026); `tests/conftest.py` keeps only the shard's files when `CI_SHARDS` is set, and runs everything when it is not.
A file is never split, and each shard has its own Postgres, so tests that reuse a fixed customer code never meet another shard's rows.

The fast check gives a pull request a first answer in a couple of minutes while the shards run.
It reads `git diff --name-only` against the base branch and picks:

- every test file that names the changed code's package: a change to `app/agent/orchestration/orchestrator.py` picks the tests that mention `app.agent.orchestration`;
- the agent layout tests for any change under `app/agent/`, always, because they guard the package's boundaries and take a second;
- a changed test file itself.

A changed file named by more than 60 test files, such as `app/settings.py` or `app/agent/contracts.py`, is left to the full suite; the rest of the change is still checked, and a change under `app/agent/` still runs the layout tests.

The migration round trip is its own job, `migration-check`, and its result is part of `tests`: a migration whose downgrade fails blocks the merge even when every test passes.
It rolls back to the base branch's migration head (read with `alembic heads` from a worktree of the base branch), not one step, so a pull request that adds migrations A and B rolls back both; a base branch with more than one head fails the check.
A change to `.github/workflows/tests.yml` or `scripts/ci_fast_tests.py` runs the migration check too, so a change to the check is itself exercised.
The same script decides whether a pull request touches the schema.
Docs-only changes run no tests.
Run it by hand: `git diff --name-only origin/main...HEAD | python scripts/ci_fast_tests.py`.

The fast check does not replace the full suite: a pull request is merged as before, when the `tests` check passes, and that check now also covers the migration round trip.

The runner's environment: `DATABASE_URL` to the service, `TZ=Europe/London` (the developer Mac's zone, so day-boundary tests behave the same), `LOG_OUTPUT=text`.
No `.env` is needed; no setting is required, and the vector extension is created by the app.
`requirements-dev.txt` pins pytest and its plugins at the versions in `.venv`, so the Mac and the runner run the same tools.
A newer push to the same branch cancels a run still in progress.
The first run (10 November 2026) found that two migrations read the live `partitioning.PARTITIONED` list, which had grown since they ran, and failed on an empty database; both now pin the tables they handled, so `alembic upgrade head` replays from scratch.

Seeing a run: `gh run list --workflow tests.yml`, `gh run watch <id>`, or the Actions tab of the repository.
Running the nightly job by hand: `gh workflow run tests.yml`.

## The golden questions

`tests/golden/analytics.yaml` and `tests/golden/logspace.yaml` list, as data a non-programmer can read, what each agent is known to do.
A case is:

| key | meaning |
| --- | --- |
| `name` | unique within the file; the test id is `<profile>:<name>` |
| `question` | what is asked |
| `history` | earlier turns, optional |
| `gate` | `true` when the topic gate runs; the first reply is then its one-word verdict |
| `replies` | the scripted model's turns in order: `{tool, args}` or `{text}` |
| `expect` | `stop_reason` and `tools` (the calls behind the final answer), and optionally `declined`, `retries`, `evidence`, `withheld_figures`, `answer_contains`, `answer_excludes`, `allow_failed_calls`, `blocks` (the block kinds in order; step 19) |

The data every case runs on is `tests/golden/plant.py`: the release facts of chunk 124 (18 September 2026) and the log records of chunk 132 (30 September 2026), the same rows those tests have always planted; the golden runs plant with `week=True`, which adds one clean release on each of 16 and 17 September so a question by day has a trend to draw (step 19).

`tests/test_golden_questions_chunk165.py` runs one test per case through the gateway with the scripted model and checks every expectation, plus that every recorded tool call succeeded unless the case allows a failed one.
Two more tests hold the files: unique names, and every tool a case names is offered by the profile's namespaces.
A change to the runtime, the guards, the tools or the presentation that alters an answer fails one named case.

`scripts/golden_questions.py --profile <name> --tenant <code> [--plant]` asks the real model (the configured `ANALYTICS_AGENT_MODEL`, with the gate) the same questions and checks only what the model's words cannot change: the stop reason, the decline, the tools and the block kinds as "must include", and the forbidden text.
A case that names `blocks` is judged live by those blocks and by its data tools only (the drawing route, a table or tiles or the lift's own chart, is the model's choice); a case without `blocks` keeps the tool check, and scripted runs stay exact.
It prints one line per case with the tools called and the blocks drawn, and ends with `<profile>: N of M cases pass`, the score the presentation policy is measured by (step 19).
On the Matrix server it runs against the live model: `cd /opt/RAG-Pipeline/RAG-PipeLine && PYTHONPATH=. venv/bin/python scripts/golden_questions.py --profile analytics --tenant golden --plant`.
With `--plant` it plants the test dataset for the tenant first, which is what the nightly job does on its empty database.
A prompt edit that makes the real model stop calling a tool, answer an off-topic question, or quote a secret fails the nightly run; that is the regression the snapshot test cannot see.

## The secrets the nightly job needs

Repository secrets `BEDROCK_AWS_ACCESS_KEY_ID` and `BEDROCK_AWS_SECRET_ACCESS_KEY` for an IAM user allowed to invoke Bedrock in `eu-west-2` and nothing else, and the repository variable `ANALYTICS_AGENT_MODEL` with the model string the server uses.
Until they exist the job prints a notice and passes.

## Adding a case

Write the question, the replies the scripted model should give, and the expectations; run `pytest tests/test_golden_questions_chunk165.py -k <name>`.
The fifteen step 19 cases at the end of `analytics.yaml` are the questions people actually asked in Teams in the first two days, each with the shape the policy expects (a chart with findings, key figures, a table, a limitation named instead of a cause).
The four step 20 cases ask who was active, per day, per hour (the heat map), with first and last call, and devices per day, over `plant_activity`: ten WMS transactions on 16 to 18 September 2026 for three users on three handhelds, planted with `week=True` and wiped with the tenant.
A question for the live run must say its date ("on 18 September 2026"): the real model runs on the real calendar, and "today" or "this week" would point at days the planted data does not cover.
A case should describe behaviour the agent has, not behaviour you wish it had: the file is the record, the chunk tests are the proof.
