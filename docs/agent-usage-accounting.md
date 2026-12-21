# Usage accounting and the failure sentences

Since 10 November 2026 (step 19 of `docs/esmart-agent-execution-plan.md`) every model call the agent makes is recorded where it passes, the provider guard, summed per tenant, UTC day, provider and model into `usage_daily` after each run, priced from a list the operator supplies, and shown on an admin endpoint.
The sentence a Teams user reads when a run fails now depends on what any provider said, not only Anthropic.
Answers do not change.

## Where a call is recorded

The provider guard (`app/agent/router/health.py`) reports every attempt to the run's `RunTrace` through `on_call`: provider, model, latency, outcome, and the tokens the provider reported (`usage_metadata`: input, output, and input read from the provider's cache).
The gate's call, every loop call, a failed call and the calls of an attempt that later fell back are all there; an injected test model goes through a `test` guard, so the accounting is one path.
`RunTrace.usage` sums them: `model_calls`, `input_tokens`, `output_tokens`, `cached_tokens`, and `by_model` with one row per provider and model (`calls`, `failed_calls`, tokens, `latency_ms`). It is on the `AgentResult`, in the stored trace row, and is what the accounting reads.

The gateway owns the `RunTrace` and hands it to the runtime, so a run that raised still has its tool calls and model calls: the error trace row holds them and the calls are accounted.

## `usage_daily`

One row per tenant, UTC day of the run's start, provider and model: `calls`, `failed_calls`, `input_tokens`, `output_tokens`, `cached_tokens`, `cost_usd`, `latency_ms`.
`PostgresUsageStore.add` (`app/services/agent_usage/store.py`) is one upsert per row with atomic increments, so every worker and web process adds into the same row; `cost_usd` becomes NULL for good once any call of the row ran on an unpriced model, because a partial sum would read as a real total.
Migration `c9e5a1b63d04`; a tenant purge deletes the rows.
A store that fails is logged as `agent.usage_store_failed` and never changes the answer.

## Prices

`ANALYTICS_AGENT_PRICES` is a JSON object, USD per million tokens by model string:

```
{"bedrock_converse:<model id>": {"input_per_million": 0.2, "output_per_million": 0.8, "cached_input_per_million": 0.05}}
```

`cached_input_per_million` is optional and defaults to the input price.
`cache_write_per_million` (chunk 379) is optional too and defaults to the input price.

## Three kinds of input token (chunk 379)

A provider's prompt cache gives an input token one of three prices: normal, read from the cache (cheaper), written to the cache (dearer).
`input_tokens` is always the total. `cached_tokens` is the part read from the cache and `cache_write_tokens` the part written to it; what is left is charged as normal input (`cost_of` in `app/agent/gateway/accounting.py`).
`cache_tokens_of` (`app/agent/runtime/trace.py`) reads both counts from a call's usage. A write is taken from `cache_creation`, or from the per-lifetime counts (`ephemeral_5m_input_tokens`, `ephemeral_1h_input_tokens`) when the provider gives only those, never from both.
Until this chunk a write was dropped and charged as normal input, so any saving from caching would have looked larger than it is.
Example, a price of 1.00 input, 0.10 read and 1.25 write per million: a first call of 12,000 tokens that writes 10,000 costs 10,000 x 1.25 + 2,000 x 1.00; the next call of 12,500 that reads those 10,000 costs 10,000 x 0.10 + 2,500 x 1.00.
Example: a single cold call costs more with caching than without (14,500 against 12,000 token-prices), and six calls cost less; `tests/test_agent_cache_token_accounting_chunk379.py` pins both.
The write count is in the run's usage, in each line of the usage log's `model_calls`, and in the cost of the daily totals. The daily table itself has no new column.
Nothing writes to a cache yet: no call carries a cache point, so both counts are 0 until prompt caching is built.
Prices are the operator's data, never guessed by the code: a model not listed is recorded with no cost and one `agent.cost.unpriced model=` line per run at info level.
Malformed JSON is a `ValueError` naming the setting at the first request.
`snapshot_settings` parses the list into `RunSettings.prices`, so nothing reads settings inside a run.

## Seeing it

`GET /api/v1/analytics/agent/usage?days=7` with an admin service token and `X-Customer-Code` returns the tenant's days newest first:

```
{"tenant": "acme", "since": "2026-11-04",
 "days": [{"day": "2026-11-10", "calls": 3, "failed_calls": 0, "input_tokens": 150, "output_tokens": 15,
           "cached_tokens": 0, "cost_usd": null, "latency_ms": 20,
           "models": [{"provider": "bedrock", "model": "...", "calls": 1, ..., "cost_usd": null}, ...]}]}
```

A day's `cost_usd` is null when any of its rows is unpriced.

## The failure sentence

`classify` (`app/services/model_failures.py`, re-exported as `app.agent.router.failures`) names a failed call: `throttled`, `server_error`, `timeout`, `auth` (401 or 403, Bedrock `AccessDeniedException`, `UnrecognizedClientException`, `ExpiredTokenException`, Anthropic authentication or permission errors), `billing` (a 400 whose message says credit, billing, funds, quota exceeded or payment), `unreachable` (connection and endpoint errors, which carry no status) or `other`.
It lives beside the services because the Teams consumer (`app/services/teams/consumer.py`) uses it too and the services side may not import the agent package.

`failure_message` maps the kind to the sentence: `auth` and `billing` (and the old missing-key error) say the model is unavailable and the team has been alerted; `throttled`, `server_error`, `timeout` and `unreachable` say the service is busy, try again in a minute; anything else is the generic sentence.
The gateway logs `agent.run_failed trace_id= kind= error=` so the provider's own word is in the log even when the sentence is generic.

## What later steps add

The capacity table (20); a daily cost budget as an admission rule, now that the data exists; tenant-local days; per-model prices shipped as a reviewed file rather than one setting.

## The usage log: one record per run (chunk 372)

`usage_daily` sums cost per tenant, day, provider and model.
The usage log adds what it cannot say: who asked, how the run ended and what one request cost.

- The gateway builds one record per run in `app/agent/gateway/usage_log.py` (`usage_event_row`) and hands it to the `UsageLog` port, whatever way the run ended.
- `request_id` is one per message from a person and repeats when an attempt is repeated; `run_id` is one per attempt and equals the run's trace id; `parent_run_id` names the workflow run a step belongs to.
- `outcome` is one of `answered`, `clarified`, `declined`, `fixed_reply`, `withheld`, `failed`.
- `model_calls` lists the calls per provider, model and purpose (the request's `task`), each with its tokens and cost.
- The record holds no question text, no answer text and no tool result; a test asserts it.
- `PostgresUsageLog` (`app/services/agent_usage/events.py`) writes the row to `agent_usage_events`; a repeated run id changes nothing.
- A log that fails is logged as `agent.usage_log_failed` and never fails the answer.
- Rows older than `AGENT_USAGE_RETENTION_DAYS` (365 by default) are deleted by the consumer's retention loop, and a tenant purge deletes the tenant's rows.

## Requests answered without a model (chunk 390)

"What can I ask you?", a report command such as `/brief`, an unknown command and the site-mismatch reply are answered by a rule before any model runs, outside a gateway run.
They are counted all the same: the channel calls `count_fixed_reply` (`app/agent/gateway/run.py`), which writes one usage record with the outcome `fixed_reply`, who asked, their role and the site in view, and no model call.
Example: Sam asks "what can I ask you about?"; the usage log gets one record for Sam, supervisor, Brighton, `fixed_reply`, zero tokens.
Example: the same for `/nonsense now`, which is answered with the commands Sam may use.
The record holds no text, like every usage record, and a usage log that fails never costs the reply.


## Names in the usage tool (chunk 391)

The Ask tool `app_usage` (`app/services/analytics_agent/usage_tools.py`) answers "how is the app used".
It used to list the top askers by name to anyone who may manage users or approve requests.

- Anyone who may read usage (manages users, or approves) gets the counts: people active by role, questions per day, how many people asked, actions run.
- Counts are the default for everyone, also for someone who manages users (chunk 393): a question about how many must not put names in front of a model.
- Names (the top askers, who acknowledged advisories) need all four: the tool was called with `names: true`; the person's own message asks who, which code checks from their words (`is_asking_for_names`, chunk 394), so a wrong flag from the model returns counts; the asker may manage users; and the look was written to the audit log first.
- The person's own words are the message as they typed it. Where they are not known to the tool, no name is returned.
- The audit line is `usage.names_viewed`, written in a session of its own that is committed; the tool's own session may be the read-only database user's.
- If the audit line cannot be written, no name is shown.

Example: an Admin asks "how many people used the app this week?"; the tool returns counts, no name is read and nothing is audited.
Example: an Admin asks "who asked the most this week?"; the audit log gets "Ada Admin viewed usage by name for the last 7 days", and the answer names the top askers.
Example: an approver who does not manage users asks "who asked the most?"; the tool returns the counts and "Names are shown only to people who may manage users."

The report of usage by role and site, with small groups hidden, is deferred (owner, 21 December 2026).
The no-text usage events stay as the record of requests, cost and failures.
Looking into one real customer's question is not part of usage reporting: if it is ever needed it is a separate, explicitly authorized and audited look-up.
