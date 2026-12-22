# The weekly review (Gate 2 step J, part 2)

The weekly review is one workflow run by the orchestrator (chunk H): Stock, Deliveries and Handhelds run at the same time, then Review is handed their sections.
It starts from saved metric ids (plan C10), not from a question, so the same published definitions serve Teams Ask and the review.
The code is in `app/agent/workflows/weekly_review/`, with the governed reader in `app/services/analytics_agent/weekly_review_reader.py`.

## The typed values (plan C6)

- `Week`: the tenant, one site, the first and last day, and the Stock section's saved metric ids.
- `Fact`: one checked fact with everything it rests on: metric and version, site, window, value, unit, evidence id, source, mapping version and freshness.
- `Relation`: facts related by their ids, at the same time (correlation) or one causing another (cause), with the overlap of their windows and, for a cause, the mechanism evidence.
- `StepResult`: one section: `ok` (facts found), `empty` (nothing to count), `failed` (could not check) or `not_defined` (no published definition; nothing was read), with the reason in words.
- `Brief`: the sections, the relations they prove, and the text written from them.

## The workers

- Stock reads each saved metric through `ScopedMetricReader`, under the run's frozen scope: the executor's scope check (`metric_tools.authorize`), the governed metrics tool, then the executor's check of its declared definition.
  A fact is kept only when it matches its evidence and the week asked for (`evidence.fact_problem`).
  A metric with no published definition or mapping is "not defined yet"; one that could not be read makes the section `failed` when nothing else was found, never `empty`.
- Deliveries and Handhelds have no published definition yet (owner, parked 22 Dec 2026): they say "not defined yet" and read nothing.

## Review and the C6 validator

- A proposer may suggest relations between facts by their ids; it can state no figure.
  `NoRelations` proposes nothing; a model-backed proposer goes through the LLM gateway later.
- The validator (`evidence.checked_relations`) keeps a relation only when its facts are known, their windows overlap, and the stated overlap is exactly that intersection; a cause without mechanism evidence (observation facts other than the related ones) is downgraded to a correlation; a repeated relation is kept once.
- The brief is written by code from validated facts and relations: a section that is missing says "not available this week" with its approved reason, a parked one says "not defined yet", and a figure appears only as a fact states it, with its definition, source and mapping.

Example (plan C6): f1 "H-07 offline 14:00-16:00 Thursday" and f2 "route 14 planned 14:10, left 16:10" give a correlation with overlap 14:10-16:00; a cause needs f3, "route 14's load scans queued on H-07 from 14:02, sent 16:01".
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
