# The intent classifier (chunk 373)

The intent classifier decides what a message is before any agent runs.
It lives in `app/agent/intent` and names no agent, no model and no tool.

## Three layers

1. Fixed rules settle what needs no model: access, commands, manipulation patterns. They are the host's and are wired in a later chunk.
2. One small model call scores what the rules pass on (`classifier.py`).
3. Fixed thresholds turn the checked scores into an `IntentResult` (`decision.py`).

## The scores (`scores.py`)

The model fills in one form, `record_scores`, and nothing else.

| group | options | kind |
| --- | --- | --- |
| `scope` | in_scope, meta, out_of_scope | one choice, adds up to 1 at most |
| `work` | lookup, analysis, diagnosis, action | one choice, adds up to 1 at most |
| `capabilities` | analytics, logs, tasks | independent, each 0 to 1 |
| `focus` | the shortlisted subject ids and `standalone` | one choice, adds up to 1 at most |
| `signals` | has_reference, unsupported | independent, each 0 to 1 |

Every group is an object of numbers and never a bare number.
With the two signals as bare numbers, Claude Haiku 5.5 wrote them as broken text in 9 of 16 replies; as one group, in 0 of 16 (21 December 2026).

`parse_scores` is the only way to get a `ClassifierScores`.
It refuses a reply with a named reason: `schema` (a group or an option missing or extra), `bad_score` (not a number from 0 to 1, or a choice with every option at 0), `unknown_focus` (a subject id that was not offered).

A choice may add up to less than 1.
What is missing is the model's doubt, and doubt is never scaled up into confidence.
Example: work scored lookup 0.30, analysis 0.20 stays as given, so no kind reaches its threshold and the work is `unknown`.
Example: "hello" scores every kind of work at 0, which is an honest reply; the scope `meta` decides what happens.
A choice that adds up to more than 1 is scaled down to 1.
`scope` must say something, and so must `focus` when subjects were offered; with no subject on offer a focus of 0 is accepted, because there was nothing to choose.

## The model call (`classifier.py`)

`QuestionClassifier(model).score(question, subjects=..., glossary=..., timeout_seconds=...)` sends the question, the subjects and the glossary inside a `<data>` block and asks the model to call `record_scores`.
The call is forced where the model allows it.
A model that cannot be forced (Qwen on Bedrock) is offered the form as its only tool and asked to use it; a reply in prose is then refused as `schema`.
A reply that is not the form is `schema`, a provider error is `provider_error`, no reply in time is `timeout`.
The caller hands in the chat model, already behind the gateway's guard, so this module knows nothing about providers or settings.
`INSTRUCTIONS_VERSION` changes whenever the instructions' meaning changes; it is `3` since chunk 375 (the choices may add up to less than 1, the signals are a group, and the instructions say what the assistant cannot do).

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

## Thresholds per classifier model (chunk 378)

`AGENT_CLASSIFIER_THRESHOLDS` holds the tuned thresholds as JSON, one set per classifier model string (`app/agent/intent/threshold_table.py`).
A 0.8 from one model does not mean a 0.8 from another, so the decision uses the set of the model that scored.
A set is all or nothing: a version, the seven numbers and the four work kinds; anything missing, extra or outside 0 to 1 is refused when the settings are read, with the setting's name.
A model that is not in the table decides with the untuned defaults, and the event's `thresholds_version` is then `untuned`.
Example: Haiku scores a lookup at 0.7; its tuned lookup threshold is 0.9, so the work is `unknown` and the strong tier would answer.
Example: the route falls back to a model with no set of its own; the same 0.7 passes the untuned 0.6 and the work is `lookup`, recorded as `untuned` so the measurement can leave it out.
`scripts/eval_classifier.py` prints a model's tuned set as the line to put in the environment.


## Mode `on`: the classifier's result is used (chunk 385)

`AGENT_CLASSIFIER_MODE` has three values: `off` (the default), `shadow` and `on`.
With `on` the gateway asks the classifier before anything is answered, and `route` (`app/agent/gateway/routing.py`) turns the result into a run plan (`app/agent/orchestration/run_plan.py`).

| the plan says | what happens | answer model called | usage outcome |
| --- | --- | --- | --- |
| decline | the profile's own decline text | no | `declined` |
| short reply | the fixed greeting | no | `fixed_reply` |
| cannot yet | the fixed "I can't do that yet" reply | no | `fixed_reply` |
| ask | "Which of these do you mean?" with the subjects, or a request to rephrase when there is nothing to offer | no | `clarified` |
| answer, but the permissions took away what was asked for | "You do not have permission to do that." | no | `declined` |
| answer | the runtime runs with the plan | yes | as before |

The fixed texts are in `app/agent/gateway/replies.py`.
Every one of these is one usage record, with the classifier's call in it and no answer call.

A classifier that fails (a reply that is not the form, a timeout, no allowed model) is never guessed around: the person is asked to say it again, and no answer model and no tool runs.
The trace holds a `classifier_failed` event with the reason.

A routed answer differs from today's in four ways.

- Its tools are the planned ones, cut again by the person's permissions (`docs/agent-tool-registry.md`).
- Its tier is the plan's, so the route table picks the model (`docs/agent-router.md`).
- It is sent no earlier turn. When the question refers back, it gets the one chosen subject as a data note (`subject_note`), with the person's own words kept apart from a tool's choices, and it fetches every figure again.
  Example: after three unrelated questions the person writes "and the day before?"; the answer model is sent that question and `The person named: route=14`, and none of the three earlier answers.
- The topic gate's own model call is not made a second time; the trace lists the gate as skipped.

"You may not do that" is kept apart from "I can't do that yet".
A request is refused for access only when the permissions took away the very thing it is for: the tool of its command, or every tool that writes when the work is an action.
A hidden tool the request does not need never refuses it.
Example: `/create-user Sam` by someone without that permission gets the access refusal, with no answer model called.
Example: the same person asks "how many short releases today?" and is answered; the user management tools they may not use are simply not shown.

An action command the person may use is named by the rule layer (`slash.command_tool`, `AgentRequest.command_tool`).
It makes the work an action whatever the model scored, and the run is shown that one tool of the write group.
Example: `/remind-me check Brighton at 3`, scored as a lookup with a low `tasks` score, still gets `propose_reminder`, and not the schedule or user tools.

Not built yet: the clarification as a card with buttons (the reply is text today), and the reply for a question that names another site than the selected one.
The mode is never switched on by a deploy; it is a setting the owner changes on a server.

## A question that names another site (chunk 389)

The site a question reads is always the one selected in the context bar; it is never taken from the wording.
With the mode `on`, a question that names a different site the person holds is answered before any model runs (`app/services/ask/site_mismatch.py`, applied in `before_the_model`): "You have Brighton selected. Switch to London or All sites in the site picker to ask about London."
No figure is shown and no model is called.

- A site is recognised by its name as whole words in any case, or by its code exactly as written. A code in lower case is not matched, because a short code can be an ordinary word.
- With All sites selected, or when the question names only the selected site, nothing happens here.
- A site the person does not hold is not offered as a switch; it is left to the access rules, which say that it is outside their sites.
- A slash command is never treated as a mismatch.
- With the mode `off` or `shadow` the question goes to the model as today.

Example: Sam has Brighton selected and asks "how many releases were short at LON today?". He holds London, so he is told to switch.
Example: a picker who holds only Brighton asks the same. London is not theirs to switch to, so the question goes on and the access rules answer.
