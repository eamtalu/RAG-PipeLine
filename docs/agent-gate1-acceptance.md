# Gate 1 acceptance: the design's tests and the tests that prove them

Gate 1 is Ask routing: the classifier, the context it selects, the tool cut, the clarification card, usage events, the trace viewer and the prompt cache point.
The design lists twenty tests for it.
This page says, for each, which real tests prove it, and what is deferred.
Routing stays off until this list passes and the telemetry coverage check passes on the development server (`docs/agent-release-evals.md`).

Run the whole list with the command at the end of this page.

| # | What must hold | Status | Proven by |
| --- | --- | --- | --- |
| 0 | A message the input checks reject is declined before the classifier: no classifier call, no answer model, no tool, in `on`, `shadow` and `off` | passes | `test_agent_input_checks_chunk399` |
| 1 | A malformed or late classifier reply: in mode `on` one request to rephrase and no answer model; in shadow only recorded | passes | `test_agent_mode_on_chunk385` (a classifier failure asks once), `test_agent_intent_shadow_chunk373` (failure in shadow, hanging classifier) |
| 2 | A subject the classifier invents is a classifier failure | passes | `test_agent_classifier_chunk373` (an invented subject is a failure) |
| 3 | After a person lost a site, its subjects are not offered | passes | `test_agent_subject_memory_chunk381` (after losing Brighton), `test_agent_subject_store_chunk381`, `test_agent_focus_subjects_chunk380` |
| 4 | Unknown intent widens reading, never writing | passes | `test_agent_run_plan_chunk382` (no capability in doubt offers every read group and never a write group) |
| 4b | Tool visibility, execution authorization and approval are three checks: hidden in a planned run, refused by the tool itself in every run, re-checked when the change is confirmed | passes | `test_agent_tool_checks_chunk399` |
| 8 | A forbidden provider is never called, on a fallback or in shadow | passes for Gate 1 | `test_agent_provider_policy_chunk372`, `test_agent_intent_shadow_chunk373`. The workflow replay part belongs to Gate 2. |
| 10 | Text that was read is data, never an instruction | passes for Gate 1 | `test_agent_classifier_chunk373` (sent as data), `test_agent_focus_subjects_chunk380` (the note is marked as data). The MCP part belongs to Gate 2. |
| 11 | An approval or a delivery after access was removed is refused | passes | `test_routine_proposals_chunk251` (accepting after the receiver was deactivated, after the site was taken away), `test_triggers_chunk306c` (a revoked right skips the post), `test_delivery_checks_chunk298` |
| 12 | No profile can switch off a platform check, or move one past its stage | passes | `test_agent_gate1_acceptance_chunk398` (a profile that leaves one out cannot be run), `test_agent_safeguard_map_chunk398` (order applies inside a stage only; the map names real code and tests; see `docs/agent-safeguards.md`) |
| 13 | An over-quota request is never classified; a forbidden provider is never reached | passes | `test_agent_intent_shadow_chunk373` (refused by a quota), `test_agent_provider_policy_chunk372` |
| 14 | Access removed while an answer was prepared: the answer is not sent | **partial** | Fresh answers: `test_agent_gate1_acceptance_chunk398` (Ask removed), `test_answer_delivery_scope_chunk400` (one contributing site lost while Ask still works; another company in use). Not covered: an answer replayed from the run ledger after a failed first send is sent as stored, accepted for Gate 1 by the owner and tracked separately. |
| 18 | Arguments a tool's form rejects never reach the tool's code | passes | `test_agent_tool_arguments_chunk398` ("7" becomes 7, "many" is refused, nothing missing is guessed) |
| 19 | The first classifier failure: one request to rephrase, no context sent to an answer model | passes | `test_agent_mode_on_chunk385`, `test_agent_clarification_card_chunk386` |
| 21 | Attempts inside one run | passes in part, one part deferred | Fallback, one nudge and at most two drafts: `test_agent_model_router_chunk167`, `test_agent_repeated_question_chunk170`, `test_agent_guards_pipeline_chunk164`. A run that proposed a write is not drafted again: `test_agent_gate1_acceptance_chunk398`. **Deferred:** trying again on a stronger model after a withheld draft. |
| 22 | A reply to a clarification that is still unclear, or that fails the classifier: a plain request, no second card | passes | `test_agent_clarification_card_chunk386`, `test_agent_gate1_acceptance_chunk398` |
| 23 | Nothing can serve it: "I can't do that yet"; no permission: the access refusal; an allowed command is the command | passes | `test_agent_mode_on_chunk385`, `test_agent_run_plan_chunk382`, `test_agent_intent_chunk373` |
| 24 | Tiers only go up; a failure after a proposed write does not start the run again | passes | `test_agent_routes_chunk372`, `test_agent_gate1_acceptance_chunk398` (not run again after a write; a read still uses the fallback) |
| 25 | Own watch once; own reminder on its usual form; a reminder for someone else waits for their acceptance; a command the role may not use cannot run | passes; one part **deferred** | `test_watchlist_chunk185`, `test_watchlist_ask_chunk186`, `test_teams_tasks_chunk180`, `test_routine_proposals_chunk251` (a colleague accepts first, proposed from the screen), `test_agent_mode_on_chunk385`, `test_agent_permitted_tools_chunk384`. **Deferred:** asking the agent to propose a reminder for a colleague. |
| 26 | A question about another site gets the reply to switch site; a stale card does nothing | passes | `test_ask_site_mismatch_chunk389`, `test_teams_clarification_button_path_chunk388` |
| 27 | Usage events hold no text and count replies without a model; the trace viewer reads a run and refuses live data | passes | `test_agent_usage_log_chunk372`, `test_agent_fixed_reply_usage_chunk390`, `test_agent_inspect_run_chunk392`, `test_trace_review_guard_chunk393` |
| 28 | `app_usage`: counts by default; names only when asked for, by someone who may manage users, after the audit entry | passes | `test_app_usage_names_chunk391` |

## Deferred, and why

- **Trying again on a stronger model after a withheld draft (part of test 21).** When the model cannot back up a figure, the figure is withheld; that is the safe outcome. A retry on a stronger model might recover a useful answer. It is a quality improvement, not a safety fix, and it needs a run to change model half way, which the runtime does not allow today. Decided by the owner on 21 December 2026.
- **The workflow replay part of test 8 and the MCP part of test 10.** Workflows and MCP servers are Gate 2.
- **Asking the agent to propose a reminder for a colleague (part of test 25).** A colleague's reminder is proposed from the screen and waits for their acceptance; through chat the agent proposes only the person's own. A new feature, not a safety fix. Decided by the owner on 21 December 2026.

## Known limits, tracked separately

- Test 14: a stored answer re-sent after a failed first send is not checked again. Accepted for Gate 1 by the owner on 21 December 2026. It does not let a new request through after access was removed.
- Test 18: the check knows exactly the schema keywords the tools use today; a test fails when a tool starts using another one.

## Gate 1 status

Routing is switched on first on the development server, after a controlled smoke test (`docs/agent-dev-smoke-test.md`) that replaced the shadow observation period (owner, 22 December 2026).
The smoke test checks the same release conditions over its own window: this list green, telemetry complete, and each scenario read from its trace and usage events.
The one partial item is the stored-retry exception the owner accepted for Gate 1.

## Running the list

```
PYTHONPATH=. .venv/bin/python -m pytest -q \
  tests/test_agent_mode_on_chunk385.py tests/test_agent_intent_shadow_chunk373.py \
  tests/test_agent_classifier_chunk373.py tests/test_agent_intent_chunk373.py \
  tests/test_agent_subject_memory_chunk381.py tests/test_agent_subject_store_chunk381.py \
  tests/test_agent_focus_subjects_chunk380.py tests/test_agent_run_plan_chunk382.py \
  tests/test_agent_provider_policy_chunk372.py tests/test_agent_routes_chunk372.py \
  tests/test_routine_proposals_chunk251.py tests/test_triggers_chunk306c.py \
  tests/test_delivery_checks_chunk298.py tests/test_agent_gate1_acceptance_chunk398.py \
  tests/test_agent_tool_arguments_chunk398.py tests/test_agent_clarification_card_chunk386.py \
  tests/test_agent_model_router_chunk167.py tests/test_agent_repeated_question_chunk170.py \
  tests/test_agent_guards_pipeline_chunk164.py tests/test_watchlist_chunk185.py \
  tests/test_watchlist_ask_chunk186.py tests/test_teams_tasks_chunk180.py \
  tests/test_agent_permitted_tools_chunk384.py tests/test_ask_site_mismatch_chunk389.py \
  tests/test_teams_clarification_button_path_chunk388.py tests/test_agent_usage_log_chunk372.py \
  tests/test_agent_fixed_reply_usage_chunk390.py tests/test_agent_inspect_run_chunk392.py \
  tests/test_trace_review_guard_chunk393.py tests/test_app_usage_names_chunk391.py \
  tests/test_agent_mixed_topic_acceptance_chunk387.py tests/test_agent_safeguard_map_chunk398.py \
  tests/test_agent_input_checks_chunk399.py tests/test_agent_tool_checks_chunk399.py \
  tests/test_answer_delivery_scope_chunk400.py
```
