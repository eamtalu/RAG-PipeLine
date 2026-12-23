# The weekly review (Gate 2 step J, part 2)

The weekly review is one workflow run by the orchestrator (chunk H): Stock, Deliveries and Handhelds run at the same time, then Review is handed their sections.
It starts from saved metric ids (plan C10), not from a question, so the same published definitions serve Teams Ask and the review.
The code is in `app/agent/workflows/weekly_review/`, with the governed reader in `app/services/analytics_agent/weekly_review_reader.py`.

## The typed values (plan C6)

- `Week`: the tenant, one site, the first and last day, and the Stock section's saved metric ids.
- `Fact`: one checked fact with everything it rests on: kind, metric and version, site, window, value, unit, evidence id (unique to the captured read), source, mapping version, the connector and its version (`adapter`, `adapter_version`), the source's watermark (`fresh_at`), when it was read (`read_at`) and whether the source counted every line (`is_complete`).
- `Relation`: observed events related by their ids, with the overlap of their windows.
- `StepResult`: one section: `ok` (figures found), `empty` (nothing to count), `failed` (could not check) or `not_defined` (no published definition; nothing was read), with the reason in words.
  A `failed` section, or one that kept some figures while another read could not be checked (`has_failures`), makes the run `partial`, so a report never reads as complete while something was not checked.
- `Brief`: the sections, the relations they prove, and the text written from them.

## The workers

- Stock reads each saved metric for the week being run through `ScopedMetricReader`: the reader refuses a scope of another tenant or site than that week's, then runs the executor's scope check (`metric_tools.authorize`), the governed metrics tool and the executor's check of its declared definition.
  A fact is kept only when it is the saved metric, matches its evidence and is the week asked for (`evidence.fact_problem`).
- Stock keeps the reasons apart: a metric with no published definition is "not defined yet"; one with no covering mapping "has no source for this period"; one whose lines all lacked an expected quantity says "no lines could be assessed", never a zero; one with some such lines is "incomplete".
- A read whose source timed out or could not be reached is the Stock step's one retry (C5, C7), counted and stored by the orchestrator, so a restart never gives a fresh budget: before its last attempt the step hands over what it checked (`RetryWithProgress`: the facts kept, the reads settled, the reads pending), the orchestrator stores it on the running step and gives it back, and the next attempt re-reads only the first failed read (the step's one read retry; any other failed read is named at once); on the last attempt (`is_last_attempt`) the figures read stand, the failure is named in the section, and the section's `has_failures` makes the run `partial`.
- Deliveries and Handhelds have no published definition yet (owner, parked 22 Dec 2026): they say "not defined yet" and read nothing.

## Review and the C6 validator

- A proposer may suggest relations between facts by their ids; it can state no figure.
  `NoRelations` proposes nothing; a model-backed proposer goes through the LLM gateway later (chunk L).
  A proposer that fails or answers with something else is ignored, and the brief keeps its checked sections.
- The validator (`evidence.checked_relations`) relates observed events only: totals over one reporting window are not events "at the same time".
  A relation stands only when its facts are known, their windows overlap and the stated overlap is exactly that intersection; one relation said in another order or time notation is kept once.
- No cause stands yet: mechanism evidence must be typed to link the very device, route and events in order, and none exists until the handheld definitions are published, so every proposed cause is kept as a correlation only.
- The brief is written by code from validated facts and relations: a missing section says "not available this week" with its approved reason, a parked one "not defined yet", a figure appears only as a fact states it (with its definition, source and mapping), and an event's times are shown in UTC so a clock change never reads backwards.

Example (plan C6): f1 "H-07 offline 14:00-16:00 Thursday" and f2 "route 14 planned 14:10, left 16:10" give a correlation with overlap 14:10-16:00; a cause will need typed evidence such as "route 14's load scans queued on H-07 from 14:02, sent 16:01".
Today no handheld facts exist (parked), so a Brighton brief reads:

```
Stock:
- fill_rate at BRI, 2026-12-15 to 2026-12-21: 95.5% (definition fill_rate v1, source wms, mapping v1)
Deliveries: not defined yet: delivery performance is parked until its definition is decided
Handhelds: not defined yet: handheld offline intervals are parked until their definition is decided
```

## Review of step J part 2 (Codex, 22 Dec 2026)

- The reader is bound to its week: a scope of another tenant or site, or days other than the week's, is refused (`scope_mismatch`) before anything is read.
- Only observed events can be related: totals over one reporting window are not events "at the same time".
  No cause stands yet: mechanism evidence must be typed to link the very device, route and events in order, and none exists until the handheld definitions are published, so every proposed cause is kept as a correlation only.
- A source timeout or connection failure is retried once by the orchestrator (C5); if it fails again the Stock section is missing and the run ends `partial`, so the brief says "not available this week".
- Stock keeps apart: not defined yet (no published definition), no source for this period (no covering mapping), incomplete (lines with no expected quantity; the fact keeps `is_complete`), and nothing to count.
- A fact must be the saved metric it was read for, and its evidence id names that very read, with the time of its data; a fact whose freshness or completeness differs from its evidence is rejected.
- A proposer that fails or answers with something else is ignored: the brief keeps its checked sections, without relations.
- An observation shows its own times ("2026-12-17 14:00 to 2026-12-17 16:00"); only a figure's whole days are shown as days.

## Second review of step J part 2 (Codex, 22 Dec 2026)

- Every read names the week being run; the reader holds only a scope, so a reader reused with another tenant's scope is refused for this week.
- A sibling metric's timeout keeps the figures already read; a `failed` section makes the run `partial`.
- A count over lines none of which could be judged is "no lines could be assessed", never a zero.
- Every captured read has its own evidence id (a fingerprint of the whole result); the watermark and the read time are kept apart, and a fact's kind is checked against its evidence, so a weekly figure cannot be relabelled as an event.
- Relations are kept once whatever the order of their facts or the notation of their times; events are shown in UTC.

## Third review of step J part 2 (Codex, 22 Dec 2026)

- A mixed failure (fill rate 90%, short lines timing out) retries the failed read once in the worker: if it works, both figures stand and the run is `done`; if not, the 90% stands, the failure is named, and the run is `partial`.
- A fact records the connector and its version that read it, validated against the governed result and kept when stored.

## Fourth review of step J part 2 (Codex, 22 Dec 2026)

- The Stock step has one retry in all (C5, C7); the fifth review moved it to the orchestrator's stored attempt count (below).
- A failed read says why in fixed words ("the source did not respond in time", "the source could not be reached", "the source sent data that failed its checks"), never the source's own message; a Stock section with no figure reads "Stock: not available this week: ...", as C5 says.

## Fifth review of step J part 2 (Codex, 22 Dec 2026)

- The Stock step's retry is the orchestrator's: it stores each attempt before running it and tells the step whether it is the last (`StepRunner.run(..., is_last_attempt=...)`), so a process that stops during the retry gives no fresh budget on resume.
  Example: fill rate read, short lines and units short timing out: the first attempt reads all three, names units short at once and asks for the retry of short lines; the second re-reads short lines alone and, being the last, keeps the 90% and names both failures; four reads, two stored attempts, run `partial`.
  If the process stops during the second attempt, the resumed run does not run Stock a third time and reads nothing: the section is built from the saved progress, keeping the 90% and naming the unfinished read ("the step was interrupted"), and the run is `partial`.

## Sixth review of step J part 2 (Codex, 22 Dec 2026)

- The retry re-reads only the failed reads and keeps the figures already checked, after a restart too: fill rate read (90%) and short lines timing out, then short lines served on the retry, gives both figures and a `done` run, and fill rate is not read again.
  Example of reads with two timeouts: fill rate, short lines, units short, then short lines alone (seventh review); four reads, two stored attempts.

## Seventh review of step J part 2 (Codex, 22 Dec 2026)

- One read is retried per step (C5, C7): when short lines and units short both time out, only short lines (the first in the plan's order) is read again, and units short is named "could not be read: the source did not respond in time"; four reads in all.
- A step whose attempts ran out with saved progress, a crash during its last attempt included, ends from that progress (`WeeklyReviewRunner.finalize`), reading nothing again: the 90% stands, the unfinished reads are named ("could not be read: the step was interrupted"), and the run is `partial`.

## Eighth review of step J part 2 (Codex, 22 Dec 2026)

- A week may not name a saved metric twice (`Week` refuses it when made or loaded).
- An ordinary error while finalizing saved progress is a step failure: Review still runs and the brief names Stock "not available this week"; a cancellation still stops the run.
- A finalized section gives the real reason of the last attempt ("the source did not respond in time" for a timeout), keeping "the step was interrupted" for a stopped run.

## Ninth review of step J part 2 (Codex, 22 Dec 2026)

- A known database failure on the way to a figure (a pool or statement timeout, or a lost connection, during the dictionary lookup too) is that metric's refusal (`timed_out` or `upstream_failed`), so Stock keeps what it read and retries only that read; a cancellation or an unexpected error still escapes.
  Example: fill rate read (90%), short lines' lookup times out: the retry reads short lines alone, both figures stand, and the run is `done`.

## Tenth review of step J part 2 (Codex, 22 Dec 2026)

- A PostgreSQL statement timeout reaches the reader as the driver's generic error with SQLSTATE 57014; it is that metric's `timed_out` refusal too, so Stock retries only that read; any other database error (a unique violation, say) still escapes as the bug it is.

## Eleventh review of step J part 2 (Codex, 22 Dec 2026)

- One classifier at the reader's boundary decides which failures on the way to a figure are that metric's refusal (`database_failure_kind`): a timeout or SQLSTATE 57014 is `timed_out`; a refused or lost connection (a `ConnectionError`, SQLSTATE class 08, an invalidated connection, an operational error) is `upstream_failed`; anything else, and a cancellation, escapes.
  Example: fill rate read (90%), short lines' lookup loses its connection: the retry reads short lines alone, both figures stand, and the run is `done`.

## Twelfth review of step J part 2 (Codex, 22 Dec 2026)

- A database host name that could not be resolved for now (`socket.gaierror`) is a lost connection too: that metric's `upstream_failed` refusal, retried alone; other `OSError`s are not caught.

## Thirteenth review of step J part 2 (Codex, 22 Dec 2026)

- A socket that could not reach the database is known by its errno (`SOCKET_FAILURES`): unreachable network or host, network or host down, refused, reset or aborted connection are `upstream_failed`, a socket timeout `timed_out`; any other `OSError` (a missing file, say) escapes.

## The weekly review as a routine (Gate 2 step L, chunk 418)

The weekly review runs from the scheduler as a routine whose `source` names the workflow, the saved metric ids and the one task tool it may propose through:

```json
{"workflow": "weekly_review", "stock_metrics": ["fill_rate", "short_lines"],
 "task_tool": {"server": "tasks", "tool": "create_site_task",
               "title_argument": "title", "site_argument": "site_id"}}
```

The tasks runner fires it like any routine: one ledger row, the owner's scope frozen, then the workflow (`app/services/analytics_agent/weekly_review_routine.py`) instead of a question.
The review is about one site and the full Monday-to-Sunday week before the firing, in the customer's own days.
The workflow runs under the firing's own id, so a resumed firing reuses its finished steps and proposes the same operations, never a second set.

After the brief is written, a fixed rule in code (`app/agent/workflows/weekly_review/actions.py`) reads its checked relations.
For each scanner whose own check is due (chunk 423: 60 own minutes cut off or 3 own gaps in the period), it proposes one task, "Check handheld <device>", through the routine's task tool, for the review's site.
The proposal is stored by the step K executor before anything is delivered, bound to the routine's owner, and sent as an Approve card.

- The brief goes to the owner's Results at once, with its card; nothing waits for the approval.
- A channel post carries the brief but never the card: an Approve card belongs to one person.
- Pressing Approve sends `mcp_approve` with the card's approval id and revision (contract 3.61); the edge queues it on `POST /api/v2/approvals/commands` after checking `run_actions`, and the backend's executor decides.
- Two presses create one task; someone else's press, an old card, lost access or a changed tool writes nothing and says why.
- A routine that names no task tool, or a tool the tenant does not approve as a write about the same site argument, gives no card.

A person schedules a published review with New review on the Triggers page in Teams (chunk 424, below); the server-side `save_weekly_review` (site, saved metric ids named once, optional task tool, Monday 07:00 by default) saves one with its own metrics or tool, through the same path, so it is booked, rebooked and listed like every routine.

Every firing checks its owner before anything is read, again when a stopped run is resumed, and again before the result is released: an active record, Ask at the site, and the run's company still enabled.
A firing that fails this check is recorded as skipped with the reason, and nothing is read or delivered.

The workflow run's id is the firing's own (the routine and its planned time), so the attempt after a crash resumes it.
If another process still holds the run's claim, the attempt leaves no ledger row and books nothing; a later tick takes the firing up once the claim has lapsed (ten minutes), and only the unfinished steps run.

A routine is saved with the scope of its moment (the company in use and the site), so a firing after the company changed is refused, and the week stored with a firing names its company: an attempt under another company or site never reuses the first attempt's figures.
The ledger row's id is the firing's own too, so a channel post queued just before a crash still finds its run on the next attempt.

At every send attempt the channel dispatcher checks the delivery's own destination: the group it was queued for, still holding the very channel it goes to, or for a direct post that channel itself; never the routine's target as edited since.
For a workflow routine, the owner's Ask at the run's sites and the run's company are checked again at every delivery and whenever the result is shown.
A group's channel is checked for its own company and sites at every send as well, whatever its group says.
A post whose run is no longer kept is never sent: nothing is left to check it against.
A routine queues one post per channel, and at the end of every attempt of a firing (also one that queued nothing: Results only, skipped or failed) the firing's unsent posts are made exactly this attempt's: whatever a dead attempt queued that this one did not is withheld, and a post of its own that an earlier attempt withheld comes back; each channel gets at most one post of a firing, whether a retry widened the group, moved to another group, changed the result or went to Results only.
A kept post whose channel was switched off at the first attempt gets its one delivery when a later attempt finds the channel on.
Every queued post carries the fingerprint of the exact result it was made for, and its key includes it and the channels it goes to, so a retry whose group now holds another channel queues for that channel: a post queued by an attempt that died is refused at sending once its run was made again with another result, and the new result queues its own post.
A weekly review is saved and run only under one concrete company, the space's enabled company when it was saved; the routine's preview on the Routines page says "Ready in Results." and never shows the brief's figures.
An owner who lost the run's scope loses the result; a destination that no longer takes it loses only that post, and the owner is told why while their own copy stays in Results (plan test 20).

The reply to an Approve press is written from the approval's stored status: "Done" only for a confirmed write, "Being carried out now" while another press runs it, "not known" for an unclear one, saying whether it is checked automatically or needs a person; an out-of-date card says to use the newest card.
Anyone but the bound person, and any approval that does not exist, reads only "That approval is not available.", with nothing about the action.
The consumer's loop also runs step K's recovery sweep every minute for every tenant with a due write.

Not in step L: a model that proposes relations through the gateway.
With Deliveries and Handhelds parked, there are no observations to relate in a real week, so the routine runs with no proposer (`NoRelations`); a model-backed proposer waits for those definitions.

## Chunk 422: Deliveries reads its figures

The Deliveries section reads `deliveries_on_time` and `deliveries_went` through the governed path, the same way Stock reads its saved metrics, every week.
Until a Data Publisher publishes them and maps them for the customer, the section says each is not defined yet.
Handhelds stays parked.

## Chunk 423: Handhelds reads its figures

The Handhelds section reads `handhelds_offline_minutes` and `handhelds_site_wide_outages` through the governed path, as Deliveries does, and states them only when both rest on the same scanners' gaps.
Each scanner whose check is due becomes an observation, and the only task rule proposes "Check handheld <device>" for it.
The step L rule that proposed a check because a scanner was offline while a route left late is removed: overlapping times never propose a task.
Each site-wide outage is one line of the brief, for example "1 site-wide outage: Tue 22 Dec 14:05, 10 min, 3 scanners", and proposes nothing.

## Chunk 423 part 2: daily and weekly reviews

A review routine covers a day or a week (owner, 23 Dec 2026): `save_weekly_review(..., period="day")` saves a "Daily review" that fires every day and reads yesterday; the default is a "Weekly review" on one weekday that reads the Monday-to-Sunday week before.
The same workflow runs underneath, and the device-health limits apply to the period read: 60 own minutes or 3 own gaps in the day for a daily review, in the week for a weekly one.
The brief opens with what it covers, for example "Daily review, BRI, 2026-12-27", and its section lines no longer say "this week".

## Chunk 424: scheduling a published review from Teams

The reviews are fixed and published (owner, 23 Dec 2026): a Daily review and a Weekly review, each with the sections Stock, Deliveries and Handhelds.
A person presses New review on the Triggers page (owner, 23 Dec 2026: the Routines Library is no longer reachable since step 133) and picks one, a site they can access, the time and, for a Weekly review, the weekday, and nothing else.
The edge sends `review_create {period, site_id, time, weekday?}` (contract 3.63); the backend checks the site is an active site the person may see, that they may Ask there and have room for one more routine, and saves the routine with `tasks.reviews.create`.
What it reads is the published review's (`tasks/reviews.py`): Stock reads `fill_rate` and `short_lines`, Deliveries and Handhelds their fixed figures, and a "Check H07" card goes through the `tasks` server's `create_site_task` only where the tenant approved it as a write.

- Example: Sam picks the Daily review for Brighton at 06:30; at 06:30 the next day the brief "Daily review, BRI, 2026-12-23" is in Sam's Results.
- Example: Priya picks the Weekly review for London on Friday at 16:00; it fires every Friday and reads the Monday-to-Sunday week before.
- A site outside the person's, "All sites", a Weekly review with no weekday, a Daily review with one, or a time that is not HH:MM is refused, and nothing is saved.
- The generic routine form still refuses a source that names a workflow, so no form can change a review's clock.
- The ROUTINE_TEMPLATES row carries `reviews`, the published reviews to offer; it is empty when no company is in use.
