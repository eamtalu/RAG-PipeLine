# The model router

Since 10 November 2026 (step 17 of `docs/esmart-agent-execution-plan.md`) a router sits between the settings and the runtime.
The profile names what it needs of a model, the settings name the candidates, the router keeps the candidates that can serve the needs and pins the first for the run, and when the pinned provider fails mid-run the run is tried once more from the start on the next candidate, inside the same deadline.
Answers do not change; only what happens when a provider is down.

## The profile names needs (`model` key)

`model: {tools: true, context_tokens: 16000, gate: cheap}` in both `analytics.yaml` and `logspace.yaml`.
Needs, not provider names, because the same profile runs on Ollama on a laptop and on Bedrock on the server.
`tools` says the model must call tools; `context_tokens` is the smallest context that holds the prompt and the schemas; `gate` is `cheap` when the topic gate may run on a cheaper model if one is configured, `primary` when it must run on the pinned model.
The loader (`app/agent/router/policy.py`, `ModelPolicy.from_dict`) refuses any other shape.

## The settings name candidates

| setting | meaning |
| --- | --- |
| `ANALYTICS_AGENT_MODEL` | the primary, as before |
| `ANALYTICS_AGENT_FALLBACK_MODELS` | comma-separated model strings tried in order when the pinned provider fails; empty by default |
| `ANALYTICS_AGENT_GATE_MODEL` | a cheaper model for the topic gate; empty means the pinned model |

`snapshot_settings` copies them into `ModelSettings.fallback_models` and `ModelSettings.gate_model`, so nothing in the router reads settings and the "no settings inside a run" test keeps holding.

## The adapters (`app/agent/router/providers.py`)

One adapter per prefix of the model string: `ollama`, `bedrock_converse` and `bedrock`, `anthropic`, `openai`.
Each says whether it calls tools (all do today), how wide its context is (Ollama: the configured `num_ctx`; the hosted providers: 128k until refined per model), and builds the chat model with the exact arguments `build_model` always passed (Ollama: base url, reasoning off, `num_ctx`, temperature 0; Bedrock: region, temperature 0, max tokens; Anthropic and OpenAI: none).
A prefix no adapter knows is never pinned.

## The pick (`app/agent/router/router.py`)

`ModelRouter.pick(policy, model_settings)` walks the primary and then the fallbacks, skips a candidate with no adapter or that cannot serve the needs (one `agent.router.skipped model= why=` line each), pins the first that qualifies and keeps the rest as fallbacks.
No usable candidate is a `ValueError` naming the needs, raised when the run starts.
The gate's model is the configured cheap one only when the profile says `cheap`, else the pinned model.
The breaker, the bulkhead and the tenant's budget are the checks steps 18 and 19 add here.

## The rerun (`GroundedAgent._attempts`)

The pinned model runs the whole run.
A provider exception (anything but a timeout or a cancellation) with a fallback left and time left reruns the run from the start on the next candidate, after one `agent.fallback from= to= error=` line; never mid-run, because switching providers inside a run would mix tool-call ids.
A second failure, or no fallback, propagates to the channel as before.
The whole sequence stays under the one deadline; a primary that hangs gives the timeout answer and no fallback is tried.
The result's `model` names the model that answered; the trace keeps the tool calls of every attempt; the usage counts the model calls that completed.
The gate's model is built once per run and shared by every attempt, so a fallback does not change who screened the question.

A test model injected into `GroundedAgent(model=...)` bypasses the router, as every existing test relies on.

## The provider guards (step 18)

Since step 18 every model call of a run, the gate's and the loop's, goes through a guard owned per provider (`ollama`, `bedrock`, `anthropic`, `openai`) and shared by every run of the process: the router is one object per process (`app/teams_question_steps.py` `ROUTER`, `app/api/deps.py` `model_router()`) and holds the guards in its `ProviderHealth`.
The wrap is `GuardedChatModel` (`app/agent/router/guarded.py`): LangChain's agent loop requires a `BaseChatModel` and calls `bind_tools` then `ainvoke`, so the bound runnable is wrapped too; the sync path delegates unguarded because the agent only runs async.

| guard | rule | setting (default) |
| --- | --- | --- |
| call timeout | each call runs under `asyncio.wait_for`; a call that hangs is cancelled and raises `ModelCallTimeout`, a plain exception the step 17 rerun treats as a provider failure while the run deadline still bounds the whole run | `ANALYTICS_AGENT_CALL_TIMEOUT_SECONDS` (60, under the 120 s run deadline) |
| retry | only a throttled call (HTTP 429, Bedrock `ThrottlingException`, a `RateLimit...` error) is tried once more, after half a second plus a jitter of up to one second; a server error, a timeout and anything else go straight to the rerun on the next candidate | none |
| breaker | every failed call counts and a success resets; after the threshold of consecutive failures the provider is open for the cool-down and `pick` skips it (`agent.router.skipped why=breaker open`); after the cool-down one call probes it, a success closes the breaker and a failure reopens it | `ANALYTICS_AGENT_BREAKER_FAILURES` (3), `ANALYTICS_AGENT_BREAKER_COOLDOWN_SECONDS` (30) |
| bulkhead | calls in flight per provider per process; a full bulkhead skips the provider at pick (`why=bulkhead full`) and makes a call already pinned wait for a slot within its call timeout | `ANALYTICS_AGENT_PROVIDER_BULKHEAD` (8) |

The numbers travel in the snapshot (`RunBudgets.call_timeout_seconds`, `RunSettings.resilience`), never in a settings read inside a run.
The guard is a counter rather than an `asyncio.Semaphore`, because a semaphore binds to the first event loop that uses it and the test suite runs one loop per test; the loop is single-threaded, so a counter changed between awaits is race-free.
`classify` (`app/agent/router/failures.py`) reads the HTTP status on the exception or its response, botocore's error code, and failing those the class name.
Log lines: `agent.model.retry provider= wait=`, `agent.model.failed provider= kind= error=`, `agent.breaker provider= state=`.
Since step 19 the guard also reports every attempt (provider, model, latency, outcome, tokens) to the run's trace through `on_call`, which is where the usage accounting starts (`docs/agent-usage-accounting.md`); an injected test model goes through a `test` guard so the accounting is one path.
`tests/test_agent_provider_resilience_chunk168.py` holds the documented result of a timeout, a 429 and a 500 with fake providers and an injected clock.

## Fake-provider tests

`tests/test_agent_model_router_chunk167.py`: the primary raises a server error and the fallback answers; a failure after a tool call reruns from the start; both failing propagates the second error; no fallback propagates the first; a hanging primary gives the timeout answer; the gate runs on the cheap model and the loop on the primary.

## What later steps add

The capacity table (20); per-model context sizes and an embeddings model in the policy when something embeds; breakers on the connectors' side.

## Routes: models per task and tier (chunk 372)

`ANALYTICS_AGENT_ROUTES` is a JSON object of task, then tier, then an ordered list of model strings.
The tiers are `small`, `fast`, `standard` and `strong`, weakest first.
An empty setting keeps today's model choice exactly: `ANALYTICS_AGENT_MODEL`, then the fallbacks.

```json
{"ask.answer": {"fast": ["bedrock_converse:<id>"], "strong": ["bedrock_converse:<id>"]}}
```

- A request names its task (`AgentRequest.task`, default `ask.answer`) and may name a tier (`AgentRequest.tier`).
- Without a tier, or for a task the table does not name, the run uses today's models.
- With a tier, the run may use that tier's models and then each stronger tier's, never a weaker one.
- The gateway resolves the list once, in `build_context`, into `ExecutionContext.model_candidates`.
- `None` there means "not routed"; an empty tuple means "routed, and no model is listed", which the router refuses.
- The parsing and the lookup live in `app/agent/gateway/routes.py`; nothing else reads the table.

## Provider and region rules per tenant (chunk 372)

`AGENT_PROVIDER_POLICY` is a JSON object of tenant, then rules; the key `"*"` is the default for every tenant.
A rule lists the allowed `providers` (`ollama`, `bedrock`, `anthropic`, `openai`) and, optionally, the allowed `regions`.
An empty setting allows everything.

```json
{"*": {"providers": ["bedrock"], "regions": ["<aws-region>"]}}
```

- The gateway picks the tenant's rules once, in `build_context`, into `ExecutionContext.provider_rules`.
- `ModelRouter.pick(rules=...)` skips any model outside them with one `agent.router.skipped ... why=not allowed for this tenant` line.
- A skipped model is never built, so it is never called: not as the primary, not as a fallback, not as the gate's model.
- A provider's region is its adapter's: Bedrock uses `BEDROCK_REGION`, Ollama is `local`, the direct APIs are `global`.
- The parsing lives in `app/agent/gateway/provider_policy.py`; the rule itself is `ProviderRules.allows` in `app/agent/contracts.py`.

## Secrets never leave for a provider (chunk 374)

`scrub_outbound` (`app/agent/router/outbound.py`) replaces every secret value in a payload before it is sent to a model provider.
`GuardedChatModel` and `GuardedRunnable` call it on every call, and every model of a run is built behind them, so there is no provider call it does not cover.
It covers the system prompt, the question, the history, the model's own earlier tool requests and every tool result, as text or as text blocks.
Example: a tool result holds a failed M3 request line with `M3Credentials=...`; the next model turn is sent `M3Credentials=<redacted>` and the rest of the line unchanged.
Example: the model repeats that value in the arguments of its next tool request; when that request is replayed in a later turn, the argument is sent redacted.
Image and file blocks are passed on untouched, because a text rule could only damage binary data.
The caller's messages are never changed, and a message with nothing to replace is passed on as the same object.
The rule is not a setting and not a guard a profile can list, for the same reason as the redaction of tool results in `docs/agent-guards-and-traces.md`.

## The direct Anthropic route (chunk 377)

A model string `anthropic:<model id>` calls Anthropic's own API instead of Bedrock.
It needs the package `langchain-anthropic` (in `requirements.txt`) and the key in `ANTHROPIC_API_KEY`, which the client reads from the environment.
A key that is not tied to one Console workspace is refused unless the call names the workspace; set `ANTHROPIC_WORKSPACE_ID` and the adapter sends it as the `anthropic-workspace-id` header.
The route's region is `global`, so a tenant whose provider rule lists only `bedrock`, or only an AWS region, never reaches it.
Example: with `AGENT_PROVIDER_POLICY={"*": {"providers": ["bedrock"]}}` a route that lists `anthropic:claude-haiku-5-5` first and a Bedrock model second answers from the Bedrock model.
Example: with the policy empty, as on a development machine, the direct model answers.

Checked on 21 December 2026 with one invented classifier question: `anthropic:claude-haiku-5-5` filled in the form (1,744 input and 256 output tokens, 1.4 seconds).
`anthropic:claude-opus-5-5` refuses a forced tool choice ("tool_choice: type tool and any are not supported for this model"), at the call and not when the tools are bound, so it cannot be the classifier; this does not affect answering, where no tool is forced.
Only invented data may be sent on this route until a customer has agreed to the provider.

## The prompt cache point (chunk 396)

Every answer call starts with the same front: the built-in tool descriptions, then the system instructions.
A provider with a prompt cache keeps everything up to a mark, and bills a later call that starts the same way at a fraction of the input price.

- One mark, on the system text, in the provider's own form (`app/agent/router/cache_point.py`). A provider sends the tools before the system text, so the one mark covers both.
- Placed by the provider's adapter when tools are bound (`ProviderAdapter.cache_style`, `GuardedRunnable`). Bedrock's Converse API gets a block of its own; Anthropic's API gets a property on the text block; a provider without a cache we use gets nothing.
- Answer calls only. The classifier's call and the topic gate's call are never marked.
- Nothing after the front is marked: not the conversation, not the question, not a tool result.
- Off by default. `AGENT_PROMPT_CACHE_MODELS` names the exact model strings, comma separated. Name a model only after it was measured on that provider.
- The front is the same byte for byte from question to question; a test compares two different questions.
- A routed run is shown fewer tools than an unrouted one, so each tool set has a cached front of its own.

Example: `AGENT_PROMPT_CACHE_MODELS=bedrock_converse:<model>`. The first step of a question writes the front to the cache; its second step, and the next question within the cache's lifetime, read it.
Example: the setting is empty. No call carries a mark, and requests are exactly what they were before.

Cache reads and writes are counted and priced apart from fresh input (chunk 379), in the trace, the daily cost table and the usage event.

### Measured on 21 December 2026

`scripts/probe_prompt_cache.py` asks one question of the planted test dataset with the mark off, on (cold) and on again (warm), and prints each call's fresh, cache-read and cache-write input tokens.
It calls a paid model, so `--max-usd` is required; `--passes` and `--max-steps` bound a run further.

- The fixed front with every tool is 18,328 tokens as the provider counts it (the character count divided by four had said about 13,000).
- Claude Haiku 5.5 on Bedrock: the first tool-bound step wrote 18,328 tokens, every later step read 18,328, and the next question read them from its first step. The topic gate's call (648 tokens) was never marked.
- Claude Sonnet 5.5 on Bedrock: one short cold pass, the same write of 18,328 and then a read of 18,328.
- Input cost of the same four calls on Haiku, at one price for all three passes: off 100%, cold about 54%, warm about 20%. A write costs 1.25 times and a read 0.1 times the input price.
- Not measured: the direct Anthropic route, and the smaller fronts of a routed run.
