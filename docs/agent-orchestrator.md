# The orchestrator: workflows, their state, resume and partial reports

Gate 2 chunk H (chunk 408).
Code: `app/agent/orchestration/workflow.py`, `orchestrator.py`, `workflow_state.py`, and the Postgres rows `app/services/agent_workflows/store.py` (plain rows, so it imports nothing from the agent package).

## What it is for

Ask answers one message with one agent.
A workflow, such as the weekly review, needs several agents: three that read and one that relates what they found.
The orchestrator runs those agents in a fixed order written in code, keeps a record of every step, and finishes a run that stopped half way.
No model decides what runs next.

## A plan is stages of steps

A `WorkflowPlan` has a name, the type it starts from, and stages.
The steps of one stage run at the same time.
Every step of a later stage is handed the typed results of the stage before it.

That gives three moves and no others:

- Run one: a stage with a single step.
  Example: a plan with only an Analyst step answers like Ask does today.
- Run in parallel: a stage with several steps.
  Example: on Monday at 07:00 the weekly review starts Stock, Deliveries and Handhelds together, each reading the week of 21 Dec.
- Hand off: a later stage.
  Example: Review is handed the three sections and writes the brief.

## A plan is checked before anything runs

`check_plan` refuses a plan that could go wrong half way through a person's report:

- A step whose agent writes is refused.
  Example: a step running an agent with the `actions` group fails at start-up; a change is proposed as a typed action for approval instead (chunk K).
- A hand-off between types that do not match is refused.
  Example: Review takes a section; putting Review first, where it would be handed the week, fails with "review takes Section, but the workflow hands on Week".
- An undeclared agent, a repeated step key, an empty stage, or a result type the state cannot store (no `to_record` and `from_record`) is refused.
- The registry's own rules for a declaration (tier, added checks, groups) apply to every step's agent.

## Every step is recorded

The run is stored in `workflow_runs` when it starts.
Each step is stored in `workflow_steps` when an attempt starts and again when it ends, with its input, its typed result as JSON, its status, its attempts and, when it failed, the reason.
The reason is the error's kind and message, at most 200 characters, never question or answer text.

## A failed step is tried once more, then the run goes on without it

- Example: the Stock step times out once on a slow database, works on the second try, and is stored done with two attempts.
- Example: the handheld feed is down; Handhelds fails twice, the run goes on, and Review is handed the two sections it has plus "handhelds is missing: TimeoutError: handheld feed unreachable".
  The run ends `partial`, and the report can say the section is not available this week, rather than reading silence as "no handheld went offline".

A result of the wrong type counts as a failed attempt, so a later stage is never handed something it was not written for.
When every step of a stage fails, the later stages do not run and the run ends `failed`.

## Resume after a crash

A step is written as running before it starts, so a crash leaves it visibly unfinished.
`resume` reads the run back in the same tenant only, reuses every step that is done, and runs only the rest.

- Example: the server restarts while Review is running.
  An hour later the run is resumed: Stock, Deliveries and Handhelds are reused from the stored state and only Review runs.
- Example: a second process tries to resume the same run two minutes after the first one last saved a step.
  It gets nothing to do, because a run is taken over only when nobody has touched it for ten minutes, and the takeover is one UPDATE that only one process can win.

Before anything is reused or run, resume asks `may_resume` whether the run may still go on (plan C2: access is checked again on resume).
The finished sections were read under the scope the run had before it stopped, so they are not handed on unchecked.

- Example: Dave started a weekly review for Brighton, the server crashed, and his Brighton access was removed the same morning.
  On resume the check refuses, the run ends `failed`, nothing runs, and the stored Stock section is not handed to Review; the result says "not run: access to the run was withdrawn".

Steps never write, so running an unfinished step again can repeat a read, never a change.
Writes come with chunk K, through an intent row with an idempotency key, never through a step.
A finished run that is resumed gives back its stored result and runs nothing.

## What it leaves to later chunks

- The step runner over `GroundedAgent`, the workers and their typed facts, and per-agent budgets: chunk J.
- What `may_resume` checks for a scheduled review (the person who owns the schedule still holds the scope it was frozen with) comes with the scheduler in chunk L; the runner also checks access at each agent call and tool call (chunk J), and delivery checks it again (chunk L).

## How long runs are kept

Runs and their steps are kept 30 days, like conversation history (owner, 22 Dec 2026; `AGENT_WORKFLOW_RETENTION_DAYS`).
The consumer's retention sweep deletes, in batches, runs that finished more than 30 days ago and runs that started more than 30 days ago without finishing; their steps go by the foreign key's cascade.
A tenant purge removes them at once.
