# The agent registry (chunk 407, Gate 2 chunk G)

`app/agent/orchestration/agents.py` declares every agent the platform can run.
An agent is a profile with a contract: the type it takes, the type it returns, the tool groups it reads and writes, the least tier it runs on, the checks it adds, and the kinds of work it answers.
Every agent runs on the same `GroundedAgent` runtime, so a declaration changes what an agent is offered, never how a run is guarded.

## Why it exists

Before this chunk the two Ask agents were names in `run_plan.py`, with their tiers in one dictionary and their tools in an `if`.
A third agent would have meant editing those rules by hand, and a mistake (an agent that writes being handed unclear work) would only show at run time.
Now a new agent is one declaration, and the safety rules are checked when the registry is built.

## The rules checked when a registry is built

| Rule | Why | Refused example |
| --- | --- | --- |
| Every kind of work has exactly one agent | a message must have one owner | no agent for `action`; two agents for `lookup` |
| An agent that writes answers only action work | doubt may widen reading, never writing, so unknown work always reaches a reader | an Analyst given the `actions` group |
| A group is read or written, never both | the plan offers write groups only to writers | Actions reading `actions` |
| The tier exists | the gateway can only route to known tiers | `minimum_tier="huge"` |
| An added check is one the platform knows | a typo must not look like a guard | `added_guards=("make_it_up",)` |

## The Ask agents

| Agent | Answers | Reads | Writes | Least tier |
| --- | --- | --- | --- | --- |
| `analyst` | lookup, analysis, diagnosis, unknown | analytics, logs | nothing | fast |
| `actions` | action | analytics, logs | actions | standard |

Both take an `AgentRequest` and return an `AgentResult`, and both use the `analytics` profile.
The plan they produce is unchanged by this chunk: `tests/test_agent_run_plan_chunk382.py` passes as before.

## Two examples

- A Gate 2 worker that finds the week's stock facts is declared with `input_type=AgentRequest`, `output_type=Facts` and `works=frozenset()`, because no message is routed to it; the orchestrator calls it inside the weekly review.
  `registry.can_hand_off("stock", "review")` is true only when Review takes `Handoff[Facts]`, because a later workflow stage is given the hand-off envelope (the facts that exist and the steps that are missing), never a bare `Facts`.
- Giving diagnosis its own agent on the strong tier is one `AgentSpec` with `works={"diagnosis"}` and the Analyst's works narrowed; `plan_run(..., agents=registry)` then routes "why did request 5581590 fail?" to it (`tests/test_agent_registry_chunk407.py`).

## Not in this chunk

- A per-agent budget (rounds, tokens): it is enforced by the step runner, so it comes with the runner and the workers (chunk J); the orchestrator (chunk H, `docs/agent-orchestrator.md`) only decides what runs and when.
- Workers and their typed facts: chunk J.
