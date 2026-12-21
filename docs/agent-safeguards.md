# Platform safeguards: the developer map

Every check below is owned by the platform.
Each one runs at the boundary it protects, not in one central pipeline.
The list in code is `app/agent/safeguards.py`; `tests/test_agent_safeguard_map_chunk398.py` fails when an entry names code or a test that does not exist, or when this page misses one.

## Stages, in the order a request meets them

| Stage | The question it answers | Who may change it |
| --- | --- | --- |
| admission | May this request be served at all? | nobody: settings set the limits, not whether the check runs |
| model_call | May this provider be called, and with what text? | nobody |
| input | Is the question one the assistant should take? | a profile orders these checks; it cannot leave one out |
| tool_call | May this tool run, for whom, with these arguments? | nobody |
| draft | Is the written answer backed by what the tools returned? | a profile orders these checks; it cannot leave one out |
| delivery | May this person still receive this answer, now? | nobody |

A draft and its delivery are separate questions.
An answer can be right and still be unsafe to send.
Example: every figure in Priya's answer came from a tool, so the draft checks pass; her access was removed while it was prepared, so the delivery check refuses it.
Example: Sam's routine ran at 07:00 for Brighton and Bicester; Sam lost Bicester at 06:59, so the result is not delivered even though it is correct.

## The safeguards

| Safeguard | Stage | Protects | Runs in | Proven by |
| --- | --- | --- | --- | --- |
| `quota` | admission | cost | `app/agent/gateway/run.py` `run_request` (`_admit`) | `test_a_refused_run_never_reaches_the_runtime_and_leaves_a_trace_row` |
| `provider_rules` | model_call | data residency | `app/agent/router/router.py` `ModelRouter._is_allowed` | `test_a_forbidden_fallback_is_never_built_when_the_primary_fails` |
| `outbound_scrub` | model_call | secrets | `app/agent/router/guarded.py` `GuardedRunnable.ainvoke` | `test_a_tool_loop_step_never_sends_a_secret` |
| `manipulation` | input | instructions | `app/agent/runtime/pipeline.py` `ManipulationGuard` | `test_a_manipulation_attempt_is_declined_without_calling_the_model` |
| `topic_gate` | input | scope | `app/agent/runtime/pipeline.py` `TopicGateGuard` | `test_an_off_topic_question_is_declined_after_one_gate_call` |
| `tenant_from_context` | tool_call | customer isolation | `app/agent/capabilities/registry.py` `ToolRegistry._executor` | `test_a_tool_call_runs_for_the_context_tenant_never_an_argument` |
| `permission_cut` | tool_call | access | `app/agent/capabilities/registry.py` `ToolRegistry.permitted` | `test_a_tool_whose_permission_the_person_lacks_is_not_shown` |
| `argument_check` | tool_call | correctness | `app/agent/capabilities/arguments.py` `checked_arguments` | `test_refused_arguments_never_reach_the_tools_code` |
| `no_restart_after_write` | tool_call | duplicate proposals | `app/agent/runtime/grounded.py` `GroundedAgent._attempts` | `test_a_provider_failure_after_a_proposed_write_is_not_run_again` |
| `fabrication` | draft | facts | `app/agent/runtime/pipeline.py` `FabricationGuard` | `test_figures_with_no_successful_data_call_are_withheld` |
| `ungrounded` | draft | facts | `app/agent/runtime/pipeline.py` `UngroundedGuard` | `test_a_figure_no_tool_returned_is_withheld_by_name` |
| `answer_access` | delivery | access | `app/teams_question_steps.py` `TeamsQuestionHandler._delivery_refusal` | `test_an_answer_is_not_sent_to_someone_who_lost_access_while_it_was_prepared` |
| `scheduled_result_scope` | delivery | access | `app/services/tasks/delivery.py` `check_scope` | `test_a_result_is_not_delivered_once_its_owner_lost_part_of_the_scope` |

## What a profile may and may not do

- A profile's `guards` list must name every `input` and `draft` safeguard; it fixes their order.
- A profile that leaves one out is refused when the agent is built (`GroundedAgent.required_guards`, proven by `test_a_profile_that_leaves_out_a_platform_check_cannot_be_run`).
- A profile may add checks of its own beside them, from `PROFILE_CHECKS` in `app/agent/safeguards.py`. There are none yet.
- Tests that need to run one check alone use `AgentWithChosenChecks` in `tests/agent_helpers.py`. Nothing in `app/` can lower the required list.

## Adding a safeguard

1. Put the check in the code at the boundary it protects.
2. Write the test that proves it, failing first.
3. Add one `Safeguard` entry to `app/agent/safeguards.py` and one row to the table above.
