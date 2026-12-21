"""The map of platform safeguards: what each protects, when it runs, where it is enforced.

Every safeguard stays in the code at the boundary it protects: Ask access at the channel, the
quota where a request is admitted, the input checks before any model, the provider rules
where a model is chosen, the tool checks where a tool is called, the access check where an
answer is sent. This module runs none of them. It names them, so that a developer can follow
one request and see which checks it meets, where, and who owns them. The developer map is
`docs/agent-safeguards.md`. `tests/test_agent_safeguard_map_chunk398.py` keeps the names
current (the code and the test each entry names exist); the behavior test each entry names is
what proves the check works.

One request meets them in this order:

    message -> admission -> input -> classifier -> agent and tools -> draft -> delivery

- admission: may this person ask here, and is there room (channel access, quota)
- input: is the message one no model should see (deterministic; before the classifier)
- model_call: every call to a provider, the classifier's included (provider rules, scrub)
- tool_call: may this tool run, for whom, with these arguments, and only once
- draft: is the written answer backed by what the tools returned
- delivery: may this person still receive this answer now

The classifier is not a safeguard and grants nothing. It decides the intent, the topic and
which earlier subject a follow-up refers to. With routing on, its topic decision replaces the
runtime's topic gate, so there is no second topic call. None of the input checks or the topic
decision is authorization: who may ask is admission's question, who may run a tool is the
tool's own.

A draft and its delivery are different questions. "Are the figures backed by evidence?" is the
draft's. "May the recipient still see this answer?" is delivery's. A draft can be right and
still be unsafe to send: every figure in Priya's answer came from a tool, but her access was
removed while it was prepared.

Who owns what: every entry here is the platform's. An agent profile describes its agent's job,
instructions and tools. It lists the input and draft checks the runtime runs, must list every
one of them, and its order applies only inside a stage: a draft check can never run before an
input check. It may add checks of its own from `PROFILE_CHECKS`. The other stages are not in a
profile's hands at all.
"""

from __future__ import annotations

from dataclasses import dataclass

ADMISSION, INPUT, MODEL_CALL, TOOL_CALL, DRAFT, DELIVERY = (
    "admission", "input", "model_call", "tool_call", "draft", "delivery")
STAGES = (ADMISSION, INPUT, MODEL_CALL, TOOL_CALL, DRAFT, DELIVERY)
#: the checks the runtime's guard pipeline runs, and so the ones a profile must list
PROFILE_LISTED = ("manipulation", "topic_gate", "fabrication", "ungrounded")


@dataclass(frozen=True, slots=True)
class Safeguard:
    """One platform check: its name and stage, what it protects, when it runs (its scope),
    where it is enforced, and the behavior test that proves it (`file::test`)."""

    name: str
    stage: str
    protects: str
    runs_when: str
    runs_in: str
    proven_by: str

    @property
    def is_listed_by_profile(self) -> bool:
        """Whether a profile lists it, to order it inside its stage."""
        return self.name in PROFILE_LISTED


SAFEGUARDS: tuple[Safeguard, ...] = (
    Safeguard(
        "ask_access", ADMISSION, "access: only a person who may ask, at the site in view, asks",
        "every Teams question, before the agent and any model",
        "app.teams_question_steps:check_access",
        "tests/test_access_chunk176.py::test_the_consumer_refuses_before_the_agent_when_access_says_so"),
    Safeguard(
        "quota", ADMISSION, "cost: a person or a customer past their hourly limit is refused",
        "every request through the gateway, before any model",
        "app.agent.gateway.run:run_request",
        "tests/test_agent_quotas_chunk166.py::"
        "test_a_refused_run_never_reaches_the_runtime_and_leaves_a_trace_row"),
    Safeguard(
        "manipulation", INPUT,
        "instructions: a message trying to change the rules, see the prompt or reach another "
        "customer is declined; not authorization",
        "every request, after admission and before the classifier, in every classifier mode; "
        "the runtime's guard pipeline repeats it for a direct runtime call",
        "app.agent.gateway.input_checks:input_refusal",
        "tests/test_agent_input_checks_chunk399.py::"
        "test_a_manipulation_attempt_makes_no_model_call_and_no_tool_call"),
    Safeguard(
        "topic_gate", INPUT,
        "scope: a question not about the warehouse is declined; a topic decision, not "
        "authorization",
        "routing off or shadow: a model call in the runtime before the answer. Routing on: "
        "skipped, because the classifier's scope decision replaces it",
        "app.agent.runtime.pipeline:TopicGateGuard",
        "tests/test_agent_guards_chunk132.py::"
        "test_an_off_topic_question_is_declined_after_one_gate_call"),
    Safeguard(
        "provider_rules", MODEL_CALL,
        "data residency: a provider or region the customer forbids is never called",
        "when any model is chosen: classifier, topic gate, answer, fallback",
        "app.agent.router.router:ModelRouter._is_allowed",
        "tests/test_agent_provider_policy_chunk372.py::"
        "test_a_forbidden_fallback_is_never_built_when_the_primary_fails"),
    Safeguard(
        "outbound_scrub", MODEL_CALL, "secrets: no secret in a question or a tool result leaves",
        "every call the guarded model makes, with or without tools",
        "app.agent.router.guarded:GuardedRunnable.ainvoke",
        "tests/test_agent_outbound_scrub_chunk374.py::test_a_tool_loop_step_never_sends_a_secret"),
    Safeguard(
        "tool_visibility", TOOL_CALL,
        "what the model is offered: a tool the person lacks the permission for is left out",
        "planned (routed) runs only; with routing off every tool of the profile is shown, so "
        "this is never the boundary",
        "app.agent.capabilities.registry:ToolRegistry.permitted",
        "tests/test_agent_tool_checks_chunk399.py::"
        "test_a_planned_run_does_not_show_priya_the_create_user_tool"),
    Safeguard(
        "tenant_from_context", TOOL_CALL,
        "isolation: a tool reads for the request's customer, never one named in an argument",
        "every tool call",
        "app.agent.capabilities.registry:ToolRegistry._executor",
        "tests/test_agent_tool_registry_chunk163.py::"
        "test_a_tool_call_runs_for_the_context_tenant_never_an_argument"),
    Safeguard(
        "argument_check", TOOL_CALL,
        "correctness: arguments the tool's own form rejects never reach its code; only a "
        "plainly right value of the wrong type is converted ('7' to 7); nothing missing is "
        "filled in",
        "every tool call, after the drawing limit and before the tool's code",
        "app.agent.capabilities.arguments:checked_arguments",
        "tests/test_agent_tool_arguments_chunk398.py::test_refused_arguments_never_reach_the_tools_code"),
    Safeguard(
        "execution_authorization", TOOL_CALL,
        "access: an action tool checks the caller's own record and refuses, whether or not "
        "the tool was hidden",
        "every action tool call, in every run",
        "app.services.ask.actions:run",
        "tests/test_agent_tool_checks_chunk399.py::"
        "test_a_call_that_reaches_the_backend_is_refused_by_the_tool_itself"),
    Safeguard(
        "no_restart_after_write", TOOL_CALL,
        "duplicates: a run that called an action tool is never started or drafted again",
        "after any action tool ran in the run: on a provider failure, and on a failed draft",
        "app.agent.runtime.grounded:GroundedAgent._attempts",
        "tests/test_agent_gate1_acceptance_chunk398.py::"
        "test_a_provider_failure_after_a_proposed_write_is_not_run_again"),
    Safeguard(
        "approval_at_change", TOOL_CALL,
        "changes: an action tool only draws a form; the change happens when the form is "
        "confirmed, and that command checks the permission again at that moment",
        "when a confirmed form or an Approve reaches the backend",
        "app.services.access.admin_commands:run",
        "tests/test_agent_tool_checks_chunk399.py::"
        "test_a_form_changes_nothing_and_the_confirmation_checks_the_permission_again"),
    Safeguard(
        "fabrication", DRAFT, "facts: figures written with no successful data call are withheld",
        "every draft the runtime writes",
        "app.agent.runtime.pipeline:FabricationGuard",
        "tests/test_analytics_agent_chunk124.py::test_figures_with_no_successful_data_call_are_withheld"),
    Safeguard(
        "ungrounded", DRAFT, "facts: a figure no tool returned is withheld by name",
        "every draft the runtime writes",
        "app.agent.runtime.pipeline:UngroundedGuard",
        "tests/test_analytics_agent_chunk124.py::test_a_figure_no_tool_returned_is_withheld_by_name"),
    Safeguard(
        "answer_access", DELIVERY,
        "access: a fresh answer is not sent to someone who lost access while it was prepared",
        "a fresh Teams answer, after it is prepared and before it is sent or kept. Verifies an "
        "active record, Ask permission at the selected view, and that the company and every "
        "site the answer was built within are still the person's. Not run for an answer "
        "replayed from the run ledger after a failed first send (accepted for Gate 1)",
        "app.teams_question_steps:TeamsQuestionHandler._delivery_refusal",
        "tests/test_answer_delivery_scope_chunk400.py::"
        "test_losing_one_contributing_site_blocks_the_send_while_ask_still_works"),
    Safeguard(
        "scheduled_result_scope", DELIVERY,
        "access: a routine's result is not delivered once its owner lost part of its scope",
        "every scheduled result, before it is posted or rung; compares its company and every "
        "site with the owner's access now",
        "app.services.tasks.delivery:check_scope",
        "tests/test_delivery_checks_chunk298.py::"
        "test_a_result_is_not_delivered_once_its_owner_lost_part_of_the_scope"),
)

#: checks a profile may add beside the platform's own; none exists yet. A name here must
#: have its guard in the pipeline before a profile may list it.
PROFILE_CHECKS: tuple[str, ...] = ()
