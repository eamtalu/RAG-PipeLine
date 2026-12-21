# The intent classifier (chunk 373)

The intent classifier decides what a message is before any agent runs.
It lives in `app/agent/intent` and names no agent, no model and no tool.

## Three layers

1. Fixed rules settle what needs no model: access, commands, manipulation patterns. They are the host's and are wired in a later chunk.
2. One small model call scores what the rules pass on (`classifier.py`).
3. Fixed thresholds turn the checked scores into an `IntentResult` (`decision.py`).

## The scores (`scores.py`)

The model fills in one form, `record_scores`, and nothing else.

| field | meaning | kind |
| --- | --- | --- |
| `scope` | in_scope, meta, out_of_scope | one choice, adds up to 1 |
| `work` | lookup, analysis, diagnosis, action | one choice, adds up to 1 |
| `capabilities` | analytics, logs, tasks | independent, each 0 to 1 |
| `focus` | the shortlisted subject ids and `standalone` | one choice, adds up to 1 |
| `has_reference` | the message points back at something | 0 to 1 |
| `unsupported` | the message needs something no capability can do | 0 to 1 |

`parse_scores` is the only way to get a `ClassifierScores`.
It refuses a reply with a named reason: `schema` (a field missing or extra), `bad_score` (not a number from 0 to 1, or a choice that does not add up to 1 within 0.05), `unknown_focus` (a subject id that was not offered).
A choice that is only slightly off 1 is corrected; the independent scores never are.

## The model call (`classifier.py`)

`QuestionClassifier(model).score(question, subjects=..., glossary=..., timeout_seconds=...)` sends the question, the subjects and the glossary inside a `<data>` block and forces the model to call `record_scores`.
A reply that is not the form is `schema`, a provider error is `provider_error`, no reply in time is `timeout`.
The caller hands in the chat model, already behind the gateway's guard, so this module knows nothing about providers or settings.
`INSTRUCTIONS_VERSION` changes whenever the instructions' meaning changes.

## The decision (`decision.py`)

`decide(scores, thresholds, work_override=None)` is a pure function.

- Scope: out_of_scope or meta only when the model is sure; doubt lets the question through.
- Work: the likeliest kind when it reaches its threshold, else `unknown`.
- Capabilities: one is left out only below `capability_exclude`; anything in doubt stays offered.
- Unsupported candidate: only when `unsupported` is high and no capability is wanted, and never for an allowed command.
- Focus, first match wins: no saved subject (ask to rephrase when the message points back, else standalone); two options within the margin (ask, offering the close subjects); standalone leads (ask when the message points back); a weak leader (the same); otherwise the leader is carried.

`Thresholds` belongs to one classifier model and carries a `version`; the defaults are untuned starting values.

## Shadow mode (`app/agent/gateway/shadow.py`)

`AGENT_CLASSIFIER_MODE` is `off` (the default) or `shadow`.
In shadow mode every admitted question is scored while today's recipe answers it.

- The answer never changes and never waits longer than `AGENT_CLASSIFIER_TIMEOUT_SECONDS`.
- The run's trace gains one event: `intent` with the decision, the scores and the versions as JSON, or `classifier_failed` with the reason.
- The classifier's model comes from the route for task `ask.classify` at tier `small`; without a route it is the gate's model or the run's own.
- The tenant's provider rules apply; a classifier model they forbid is never built (`classifier_failed`, `no_model`).
- Its model call is recorded under the purpose `ask.classify`, so the usage log shows its cost apart from the answer's.
- Until focus subjects exist (a later chunk) the classifier is given no subjects, so shadow mode measures scope, work and capabilities.
