# The orchestrator: workflows, their state, resume and partial reports

Gate 2 chunk H (chunk 408), with the changes from its review of 22 Dec 2026.
Code: `app/agent/orchestration/workflow.py`, `handoff.py`, `orchestrator.py`, `workflow_state.py`, and the Postgres rows `app/services/agent_workflows/store.py` (plain rows, so it imports nothing from the agent package).

## What it is for

Ask answers one message with one agent.
A workflow, such as the weekly review, needs several agents: three that read and one that relates what they found.
The orchestrator runs those agents in a fixed order written in code, keeps a record of every step, and finishes a run that stopped half way.
No model decides what runs next.

## A plan is stages of steps

A `WorkflowPlan` has a name, the type it starts from, and stages.
The steps of one stage run at the same time.
Every step of a later stage is handed a `Handoff` of the stage before: the typed results that exist and the steps that are missing.

That gives three moves and no others:

- Run one: a stage with a single step.
  Example: a plan with only an Analyst step answers like Ask does today.
- Run in parallel: a stage with several steps.
  Example: on Monday at 07:00 the weekly review starts Stock, Deliveries and Handhelds together, each reading the week of 21 Dec.
- Hand off: a later stage.
  Example: Review is declared to take `Handoff[Section]` and is given exactly that: the three sections, or two of them and "handhelds: timeout".

## A plan has a version

A plan carries a version the team bumps when a step's rules change without its declaration changing, such as a report builder's new definition of fill rate.
A run records `plan_version`: that version plus a fingerprint of every step's agent declaration (types, groups, tier, checks, profile), so a swapped agent changes it even if nobody bumped the version.
A run is resumed only under the version it started with.
A process on another version declines with `workflow_changed`, returns no stored section, and leaves the run unchanged, so during a rolling deploy or a rollback a process on the run's own version can still finish it; the scheduler closes the run, and starts a fresh one, only once that version is gone (chunk L).

- Example: Monday's review stops before Review; on Tuesday a new Stock builder ships as version "2026-12-29".
  A process on the new version declines Monday's run rather than put an old-rules Stock section next to new-rules steps; if the old version is still deployed somewhere it finishes the run, otherwise the scheduler closes it and starts a fresh one.
- Example: someone points the `stock` step at a worker that reads `logs` instead of `analytics`; the fingerprint changes and the same refusal follows.

## A plan is checked before anything runs

`check_plan` refuses a plan that could go wrong half way through a person's report:

- A step whose agent writes is refused.
  Example: a step running an agent with the `actions` group fails at start-up; a change is proposed as a typed action for approval instead (chunk K).
- A hand-off that does not match what the agent will really receive is refused.
  Example: Review declared to take a bare `Section` in the second stage fails with "takes Section, but stage ['stock'] hands on Handoff[Section]", because a later stage is always given the envelope.
  Example: Review put first, where it would be handed the week, fails with "review takes Handoff[Section], but the workflow hands on Week".
- An undeclared agent, a repeated step key, an empty stage, a result type the state cannot store (no `to_record` and `from_record`), or more than 100 steps (`MAX_WORKFLOW_STEPS`) is refused.
  The Postgres reload reads up to 200 steps of a run and refuses a run with more (`TooManySteps`), so a resume never sees half a run and runs finished steps again.
- The registry's own rules for a declaration (tier, added checks, groups) apply to every step's agent.

## Every attempt is recorded

The run is stored in `workflow_runs` when it starts.
Each step is stored in `workflow_steps` when an attempt starts and again when it ends, with its input, its typed result as JSON, its status, its attempts and, when it failed, its failure code.
A step's foreign key is (`customer_code`, `run_id`), so it can only belong to a run of its own tenant, and every write names the tenant.

## A failed step is tried once more, then the run goes on without it

- Example: the Stock step times out once on a slow database, works on the second try, and is stored done with two attempts.
- Example: the handheld feed is down; Handhelds fails twice, the run goes on, and Review is handed the two sections it has plus "handhelds: timeout".
  The run ends `partial`, and the report can say the section is not available this week, rather than reading silence as "no handheld went offline".

A result of the wrong type counts as a failed attempt, so a later stage is never handed something it was not written for.
When every step of a stage fails, the later stages do not run and the run ends `failed`.

## Failure codes, never error text

A missing step is named with one of a fixed set of codes, each with a message a report may show (`handoff.FAILURE_MESSAGES`):

| Code | Message |
| --- | --- |
| `timeout` | the source did not answer in time |
| `error` | the step could not be completed |
| `wrong_result` | the step returned a result of the wrong kind |
| `interrupted` | the step was interrupted and its retries are used up |
| `not_run` | not run: the stage before it had nothing to hand on |
| `access_withdrawn` | not run: access to the run was withdrawn |
| `workflow_changed` | not resumed: the workflow changed since this run started; start a fresh run |

An exception's text can carry data, such as a query with a customer's name in it.
It goes to the server log (`workflow.step_failed`) and never into the workflow state, the hand-off or a report.

## One owner at a time

The process running a run owns it by a claim token (`claimed_by`) and renews `claimed_at` every few minutes while a stage runs, as well as at every saved step.
Every write names the token: a step, a renewal, the run's ending.
A write from a process that no longer owns the run is refused, and that process stops with `ClaimLost`.
When a stage stops early, because the process is stopping or the claim was lost, every worker in it is cancelled and waited for before the stage exits, so no worker saves a result after the run let go of it.
The wait holds through a second cancellation, and the cancellation is passed on once every worker has stopped.

- Example: Review takes half an hour on a slow model.
  Its process keeps renewing, so a second process that looks at the run finds it fresh and leaves it alone.
- Example: a process stalls for an hour and another takes the run over.
  When the stalled process wakes and tries to save Review's late answer, the write is refused and the new owner's work stands.

## Resume after a crash

A step is written as running before an attempt starts, so a crash leaves it visibly unfinished and counted.
`resume` reads the run back in the same tenant only.

1. It asks `may_resume` whether the run may still be seen and go on, before it returns or reuses anything (plan C2).
   A refusal returns `failed` with no step data at all, and a running run is ended `failed`.
   It then checks the run's recorded version is this plan's version; a process on another version declines with `workflow_changed` and leaves the run unchanged.
2. A run that has ended is given back as stored, and nothing runs again.
3. A running run is taken over only when nobody renewed it for ten minutes, in one UPDATE, and its state is read again after the takeover.
4. Finished steps are reused, failed steps stay failed, and an interrupted step continues from its stored attempt count.

- Example: the server restarts while Review is running.
  An hour later the run is resumed: Stock, Deliveries and Handhelds are reused and only Review runs, as its second attempt.
- Example: Dave started a weekly review for Brighton, the server crashed, and his Brighton access was removed the same morning.
  On resume the check refuses; nothing runs, and neither the stored sections nor the earlier brief are returned.
- Example: Stock failed once, then the process died during its second attempt.
  On resume Stock is not run a third time; it is missing with `interrupted`, and the run ends `partial`.

Steps never write, so running an unfinished step again can repeat a read, never a change.
Writes come with chunk K, through an intent row with an idempotency key, never through a step.

## How long runs are kept

Runs and their steps are kept 30 days, like conversation history (owner, 22 Dec 2026; `AGENT_WORKFLOW_RETENTION_DAYS`).
The consumer's retention sweep deletes, in batches, runs that finished more than 30 days ago and runs that started more than 30 days ago without finishing; their steps go by the foreign key's cascade.
A tenant purge removes them at once.

## What it leaves to later chunks

- The step runner over `GroundedAgent`, the workers and their typed facts, and per-agent budgets: chunk J.
- What `may_resume` checks for a scheduled review (the person who owns the schedule still holds the scope it was frozen with): chunk L, with the scheduler.
  The runner also checks access at each agent call and tool call (chunk J), and delivery checks it again (chunk L).
