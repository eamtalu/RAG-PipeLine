"""The map of platform safeguards: what each protects, at which stage, where it runs.

Every safeguard stays in the code at the boundary it protects: the quota where a request is
admitted, the provider rules where a model is chosen, the argument check where a tool is
called, the access check where an answer is sent. This module does not run any of them. It
names them, so a developer sees in one place which checks the platform owns and which test
proves each; `tests/test_agent_safeguard_map_chunk398.py` fails when an entry points at code
or a test that is not there. The developer map is `docs/agent-safeguards.md`.

Stages, in the order a request meets them:

- admission: before anything runs; may this request be served at all
- model_call: every call to a model provider, whatever asked for it
- input: the question, before the answer model sees it
- tool_call: each tool call the model asks for, before the tool's code runs
- draft: the answer as written; is it backed by what the tools returned
- delivery: the answer about to be sent; may this person still receive it

A draft and its delivery are different questions. A draft can be factually right and still be
unsafe to send: Priya's figures are all backed by tool results, but her access was removed
while the answer was prepared.

Who owns what: every entry here is the platform's. An agent profile lists the `input` and
`draft` checks to fix their order, must list every one of them (a profile cannot switch one
off), and may add checks of its own from `PROFILE_CHECKS`. The other stages are not in a
profile's hands at all.
"""

from __future__ import annotations

from dataclasses import dataclass

ADMISSION, MODEL_CALL, INPUT, TOOL_CALL, DRAFT, DELIVERY = (
    "admission", "model_call", "input", "tool_call", "draft", "delivery")
STAGES = (ADMISSION, MODEL_CALL, INPUT, TOOL_CALL, DRAFT, DELIVERY)


@dataclass(frozen=True, slots=True)
class Safeguard:
    """One platform check: what it is called, its stage, what it protects, where it runs and
    the test that proves it (`file::test`)."""

    name: str
    stage: str
    protects: str
    runs_in: str
    proven_by: str

    @property
    def is_listed_by_profile(self) -> bool:
        """Whether a profile lists it to order it: the input and draft checks."""
        return self.stage in (INPUT, DRAFT)


SAFEGUARDS: tuple[Safeguard, ...] = (
    Safeguard(
        "quota", ADMISSION, "cost: a person or a customer past their hourly limit is refused",
        "app.agent.gateway.run:run_request",
        "tests/test_agent_quotas_chunk166.py::"
        "test_a_refused_run_never_reaches_the_runtime_and_leaves_a_trace_row"),
    Safeguard(
        "provider_rules", MODEL_CALL,
        "data residency: a provider or region the customer forbids is never called",
        "app.agent.router.router:ModelRouter._is_allowed",
        "tests/test_agent_provider_policy_chunk372.py::"
        "test_a_forbidden_fallback_is_never_built_when_the_primary_fails"),
    Safeguard(
        "outbound_scrub", MODEL_CALL, "secrets: no secret in a question or a tool result leaves",
        "app.agent.router.guarded:GuardedRunnable.ainvoke",
        "tests/test_agent_outbound_scrub_chunk374.py::test_a_tool_loop_step_never_sends_a_secret"),
    Safeguard(
        "manipulation", INPUT,
        "instructions: a request to change how the assistant works is declined",
        "app.agent.runtime.pipeline:ManipulationGuard",
        "tests/test_agent_guards_chunk132.py::"
        "test_a_manipulation_attempt_is_declined_without_calling_the_model"),
    Safeguard(
        "topic_gate", INPUT, "scope: a question that is not about the warehouse is declined",
        "app.agent.runtime.pipeline:TopicGateGuard",
        "tests/test_agent_guards_chunk132.py::"
        "test_an_off_topic_question_is_declined_after_one_gate_call"),
    Safeguard(
        "tenant_from_context", TOOL_CALL,
        "isolation: a tool reads for the request's customer, never one named in an argument",
        "app.agent.capabilities.registry:ToolRegistry._executor",
        "tests/test_agent_tool_registry_chunk163.py::"
        "test_a_tool_call_runs_for_the_context_tenant_never_an_argument"),
    Safeguard(
        "permission_cut", TOOL_CALL, "access: a tool the person may not use is never shown",
        "app.agent.capabilities.registry:ToolRegistry.permitted",
        "tests/test_agent_permitted_tools_chunk384.py::"
        "test_a_tool_whose_permission_the_person_lacks_is_not_shown"),
    Safeguard(
        "argument_check", TOOL_CALL,
        "correctness: arguments the tool's own form rejects never reach its code",
        "app.agent.capabilities.arguments:checked_arguments",
        "tests/test_agent_tool_arguments_chunk398.py::test_refused_arguments_never_reach_the_tools_code"),
    Safeguard(
        "no_restart_after_write", TOOL_CALL,
        "duplicates: a run that proposed a change is never started or drafted again",
        "app.agent.runtime.grounded:GroundedAgent._attempts",
        "tests/test_agent_gate1_acceptance_chunk398.py::"
        "test_a_provider_failure_after_a_proposed_write_is_not_run_again"),
    Safeguard(
        "fabrication", DRAFT, "facts: figures written with no successful data call are withheld",
        "app.agent.runtime.pipeline:FabricationGuard",
        "tests/test_analytics_agent_chunk124.py::test_figures_with_no_successful_data_call_are_withheld"),
    Safeguard(
        "ungrounded", DRAFT, "facts: a figure no tool returned is withheld by name",
        "app.agent.runtime.pipeline:UngroundedGuard",
        "tests/test_analytics_agent_chunk124.py::test_a_figure_no_tool_returned_is_withheld_by_name"),
    Safeguard(
        "answer_access", DELIVERY,
        "access: an answer is not sent to someone who lost access while it was prepared",
        "app.teams_question_steps:TeamsQuestionHandler._delivery_refusal",
        "tests/test_agent_gate1_acceptance_chunk398.py::"
        "test_an_answer_is_not_sent_to_someone_who_lost_access_while_it_was_prepared"),
    Safeguard(
        "scheduled_result_scope", DELIVERY,
        "access: a routine's result is not delivered once its owner lost part of its scope",
        "app.services.tasks.delivery:check_scope",
        "tests/test_delivery_checks_chunk298.py::"
        "test_a_result_is_not_delivered_once_its_owner_lost_part_of_the_scope"),
)

#: checks a profile may add beside the platform's own; none exists yet. A name here must
#: have its guard in the pipeline before a profile may list it.
PROFILE_CHECKS: tuple[str, ...] = ()
