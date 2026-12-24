# The business dictionary (Gate 2 chunk M)

The business dictionary says what the business means by its words: which metric a person means by "fill rate", what it counts, and which fixed-rule builder computes it.
It is kept apart from where the data comes from (source connectors, chunk N) and from how it is run (the tool registry and executor), so a new source is a reviewed mapping, not a new agent (plan C10).

Code: `app/services/business_dictionary/`; server script: `scripts/business_dictionary.py`.

## Chunk 411: metric definitions and who may publish them

A metric definition says:

- what is counted, at what grain, over which window, and how missing or incomplete data is handled;
- which fixed-rule builder computes it and which of the builder's outputs is the figure (`app/services/report_builders/BUILDERS`; a definition naming anything else is refused);
- the words people use for it (aliases), matched by their plain words, so "Fill-Rate" finds "fill rate".

A version moves through a lifecycle:

| Status | Meaning |
| --- | --- |
| draft | proposed; can still be edited; served to nobody |
| approved | a Data Publisher checked its meaning; served to nobody |
| published | the version served; never changes again |
| retired | a newer version was published |
| blocked | stopped with a reason; never served |

- Example: the owner, holding the shared Data Publisher grant, approves and publishes `fill_rate` version 1; asking for "fill rate" now finds it.
- Example: a Supervisor with no grant tries to publish; it is refused, and nothing served changes.
- Example: version 2 of `fill_rate` is published later; version 1 becomes retired in the same transaction, so there is never a moment with two served versions or none.

Two published metrics can never answer to one word.
The words of a published version are rows keyed by the word (`dictionary_terms`), written in the publishing transaction, so a clash fails the publication even when two publications race; a draft whose alias a published metric already uses is refused early too.

- Example: "service-level" and "SERVICE level" are the same plain words; the second metric to be published with them is refused, and asking for "Service Level" finds the first.

A lookup by words is one query that joins the word to the exact version owning it and requires that version to be published, so a newer version published at the same moment can never answer for a word it dropped (second review of chunk 411).

Every change locks the version's row first, so an edit and an approval never interleave (review of chunk 411): an edit in progress makes the approval wait, and an edit after approval is refused.

### The Data Publisher role

Approving, publishing and blocking need the Data Publisher role (owner, 22 Dec 2026, Q2 a).
It is a grant with a scope, stored in `dictionary_role_grants`, never a hard-coded person:

- `*` covers the shared definitions; during the pilot only the owner holds it.
- A grant for one customer code is for that customer's own mappings later; it can never approve, publish or block a shared definition.
- A revoked grant keeps its row, with the time it ended, for the audit trail.

Grants are made from the server, where server access is the trust root, as it is for `scripts/teams_users.py`:

```
PYTHONPATH=. venv/bin/python scripts/business_dictionary.py grant <object id>
PYTHONPATH=. venv/bin/python scripts/business_dictionary.py seed --as <object id>
PYTHONPATH=. venv/bin/python scripts/business_dictionary.py approve fill_rate <version> --as <object id>
PYTHONPATH=. venv/bin/python scripts/business_dictionary.py publish fill_rate <version> --as <object id>
```

Use the version `seed` prints ("fill_rate v2"), never a remembered one: seeding beside a published v1 writes v2.
Before publishing a new version of a definition that is already served, stage its mapping: approve the new definition version, then create a mapping draft for it (`mappings.create_draft(..., metric_version=<version>)`), approve and publish that mapping; publishing it is refused unless its source's adapter computes the new builder (`fill_rate.2`), and it retires only a mapping of the same metric version, so the old version's mapping keeps serving the old version.
Only then publish the definition: the new version is served at once through its staged mapping, with no gap in coverage.
Verify with `scripts/business_dictionary.py list` and one Ask question for a site and a day you know.

### Mapping from the server (chunk 425)

Mappings have their own command, so a release's figures are served without Python (owner, 23 Dec 2026):

```
PYTHONPATH=. venv/bin/python scripts/business_dictionary.py map fill_rate <version> <space>... --as <object id>
PYTHONPATH=. venv/bin/python scripts/business_dictionary.py list --customer <space>
```

`map` finds the one builder in this build that computes the definition's formula and its source, recording the source once (one source per adapter), then drafts, approves and publishes a mapping for each data space named: every site, precedence 1, bound to that definition version.
A space where that mapping is already published is left as it is, and a draft or approved mapping a stopped run left behind is finished, never doubled.
Every space is checked before any is changed, and the run stops with the reason, writing nothing, where a person must decide:
a person without a Data Publisher grant for every space named, a blocked mapping from the builder (a rerun never undoes a block), a live mapping from another source (an all-sites precedence 1 mapping beside it would clash), or a mapping of the builder with its own sites, period or precedence.
A source key that already names another adapter is refused too, also when it is recorded by someone else while `map` runs, so a mapping never reads the wrong source.
A space named twice is refused.
Those choices are checked again under the publish lock, which every publish and block of that definition version takes, so a mapping or a block another publisher makes meanwhile is respected.
Such a late refusal is not a preflight one: spaces published earlier in the same run stay published, and the refused space keeps its approved mapping, unserved, until a person decides; run `map` again or block it.
Every publish, not only `map`'s, refuses a mapping that would be served beside another source's for the same version at the same precedence on a common site and day, because the resolver would refuse every such request; mappings for separate sites or periods at one precedence are fine.
`list --customer` shows only the mappings bound to the version listed, so a newly published version with no mapping shows none.
Mapping an approved version beside the served one stages it, so publishing the definition afterwards has no gap in coverage.

- Example: `map fill_rate 2 <live space> <test space> --as <owner>` serves fill rate version 2 from the fill-rate builder in both spaces; `list --customer <live space>` then shows "from report_builder_fill_rate (report_builder:fill_rate), mapping v1, precedence 1".
- Example: `map deliveries_on_time 1 <live space> --as <owner>` uses the delivery builder's source; run a second time it prints "already published".

### What the code proposes

`app/services/business_dictionary/seed.py` holds the drafts `fill_rate`, `lines_in_full`, `short_lines` and `units_short`, all computed by the fill-rate builder (chunk 410).
They stay drafts until a Data Publisher approves and publishes them.

### Chunk 419: fill rate version 2 (owner, 23 Dec 2026)

Fill rate is the average of each judged pick line's share filled, each line capped at 100%.
Brighton orders 10 milk and 10 bread and picks 12 milk and 8 bread: milk counts 100%, bread 80%, so the fill rate is 90%, and the extra milk never hides the missing bread.
Every line weighs the same: 1 KG of cheese half picked beside 40 tins picked in full is (50% + 100%) / 2 = 75%, never 40.5 of 41 "units".
"Pick lines fulfilled in full" stays a separate figure, 50% in the milk and bread example.
Units expected, short and over are reported per unit kind from the item list (`basic_uom` of the `item description` lookup, `app/services/analytics/item_units.py`), such as "short 2 EA, 3 KG", never summed into "5 units".
An item with no known unit is reported as "unknown", never counted as EA.
The builder makes one grouped read per place (`settle_reads.grouped_at`): the settled pick lines grouped by their short flag and by the unit their item had when each line was picked, with each line's share filled added up in the database.
So the counts always add up, a 92-day window of busy picks is still a handful of groups, and an item that moved from CS to EA during the week keeps its Monday shortage in CS.
A listed supporting line names the unit its item had at the line's own time; the item list is read in batches there, so a long list stays under the database's limit on bound parameters.
A builder's name carries its formula's version: the line-weighted formula is `fill_rate.2`.
A definition written for the earlier formula names `fill_rate`, which this build no longer has, so the metrics tool refuses it (`definition_mismatch`) rather than serve the new number under the old meaning, and a mapping to it cannot be published.
`scripts/business_dictionary.py seed` brings a changed draft up to the code's proposal, and adds a new draft version beside an approved or published one, which keeps its meaning until a Data Publisher publishes the new version.
The canonical record every source returns carries `line_share_sum` (the fill rate's numerator) and the per-unit quantities, and the contract holds the rate to its lines' shares.

## Chunk 412: sources, mappings and the resolver

A source is where facts can come from: a fixed-rule builder, an approved database view or a read-only API, with the adapter code that reaches it (`dictionary_sources`).
A mapping binds a published metric to a source for one customer, for some or all of its sites, over a covered period, with an explicit precedence (`dictionary_mappings`); it is versioned and published like a metric definition, with the same row locks.
Approving, publishing and blocking a mapping need a Data Publisher grant for `*` or for that very customer, so a customer's data owner can map their own sources but never another customer's (owner Q2 a).

The resolver (`app/services/business_dictionary/resolver.py`) is code, not a model.
For a published metric, a site and a window it:

1. refuses a site the person may not see (`not_in_scope`), before any source is looked at;
2. refuses a metric with no published definition (`no_published_metric`);
3. keeps the published mappings that cover the site and the whole window, and picks the one with the lowest precedence; none is `no_coverage`, a tie is `ambiguous_precedence`, never a guess.

The same inputs always give the same source, and the choice is returned with the mapping version and the rule ("precedence 1 of 2 covering mappings") so it can be recorded on every fact (C6).

- Example: tmp-live maps fill rate to the WMS builder for every site (precedence 1) and to a vendor API for Brighton (precedence 2); fill rate at Brighton for 21 Dec comes from the WMS.
- Example: the WMS mapping is blocked after a failed contract check; the same question now comes from the vendor API, and the trace says so.
- Example: a mapping covers only from 1 Jan 2027; a question about 21 Dec gets "no_coverage", never a number.

Sources are never combined: that needs an approved identity and deduplication rule (`identity_rule`), which no mapping uses yet (owner Q3 a).

## Chunk 413: one reusable metrics tool, and the classifier's glossary

The Analyst is offered one tool for every published metric, `get_metric` (`app/services/analytics_agent/metric_tools.py`), never one tool per KPI (owner Q1 a).
The model names the metric by its id or one of its words, the site (the selected one by default) and a window of whole days; it never writes a formula and never chooses a source.
Code then:

1. finds the published metric by its words (one query that joins the word to the exact published version owning it);
2. resolves the source for the person's scope and window (chunk 412);
3. runs the source's adapter (`app/services/source_adapters/`, here the fixed-rule fill-rate builder) over the window in the customer's time zone;
4. returns the figure with the metric's id, name, version and unit, the site and window, the source with its mapping version and the rule that chose it, whether the result is complete, and the builder's evidence.

Anything that cannot be served is a reason, never a number: `bad_window` (not whole days in order, or longer than 92 days), `no_site`, `not_in_scope`, `no_published_metric`, `no_coverage`, `ambiguous_precedence`, `source_unavailable`.

- Example: "what was fill rate at Brighton yesterday?" becomes `get_metric(metric="fill rate", start=yesterday, end=yesterday)`, answered as 91.2% from the WMS (mapping v1, fill rate v1), 257 of 303 pick lines in full.
- Example: a Brighton supervisor asks for London; the tool answers `not_in_scope` before any source is read.

The classifier is shown the published metric words (`AgentRequest.glossary`, filled by the Teams channel from `metrics.glossary()`), so a newly published metric is known by name; a dictionary that cannot be read gives an empty glossary, never a failed question.
Until a Data Publisher publishes a metric and a mapping, the glossary is empty and `get_metric` answers `no_published_metric`, so nothing a person sees changes.

## Review of step M (Codex, 22 Dec 2026)

- The tool reads only the scope's (company, warehouse) pairs (`DataScope.site_places`), so another company's history under the same warehouse code never counts, and a closed scope reads nothing.
- Every refusal is an error result (`{"error": ...}`), so it never counts as a read or as evidence for a figure the model writes.
- The site comes from the trusted context only (the selected site, or the person's one site); with All sites the tool says `all_sites_not_supported`, and a different site from the model is `site_mismatch`.
- The resolver reads the words, the exact published version and its mappings in one read-only snapshot, with coverage and precedence in SQL before any limit; a mapping serves only the metric version it was approved for.
- A source needs an adapter this build has, and a mapping is published only to an adapter that supplies the metric's figure.
- "I can't do that yet" is given only when the question names no published metric word: a classifier vote alone no longer refuses a metric the dictionary serves.
- Entities and typed relationships, and two more drafts bound to the fill-rate builder: `short_lines` ("short releases") and `units_short`.
  The delivery-performance and handheld-offline metrics wait for the owner's parked KPI decisions.

## Second review of step M (Codex, 22 Dec 2026)

- The fill-rate builder runs through the person's scoped reader (its categories, company, sites and the database's own row rules), inside its read-only snapshot; a scope without operations reads no pick row.
- All sites is refused consistently, even when only one site is active.
- The glossary holds only the metrics this customer has a published mapping for, approved for the served version, covering the person's selected site, so "I can't do that yet" is skipped only when the dictionary can serve the site; a date no mapping covers is left to the tool, which answers with an error and no number.
- A named site the person does not hold gets a fixed refusal before any read ("London is not one of your sites, so I can't answer about it here."); plan C4: no figures.
- Mappings are staged per metric version: one published per customer, metric, source and metric version; publishing locks the bound metric version and rechecks it, and retires only the same version's mapping.
- An adapter declares the kinds of source it may back, so a source labelled `api` cannot read the WMS.
- Metric relationships are bound to the reviewed version and served only while both ends are published.
- The at-risk delivery figures and the two other chunk I builders moved out of chunk M in the plan: they wait for the owner's parked KPI decisions.

## Third review of step M (Codex, 22 Dec 2026)

- Two scope entries for one warehouse ("any company / BRI" and "701 / BRI") are read once: a warehouse read for every company replaces its company-specific entries, and duplicates are dropped (`fill_rate.distinct_places`).
- A scope without operations data is refused before any read (`category_closed`), so an empty read can never become a grounded zero.
- The glossary holds each covered metric's id as well as its words, as the resolver accepts them.
- A relationship binds the exact published metric version in one transaction, locking the metric version and the entity, and is read with the published version joined in one query.
- One source per adapter (a unique adapter column), so the source a mapping names is the read that runs, never a second label on the same read.

## Fourth review of step M (Codex, 22 Dec 2026)

- A question naming a published metric covered at the person's site is offered the metrics tool alone among the data tools (`run_plan.METRICS_TOOL`), so a governed figure always comes from the dictionary and a date no mapping covers gets an error, never a number from an ad hoc tool; ad hoc questions keep every read tool. The "answered without any tool call" redraft applies to it too.
- Words are matched with accents removed and case folded on both the question and the glossary entry ("taux de conformité").
- The ER diagram marks the unique adapter column.

## Fifth review of step M (Codex, 22 Dec 2026)

- In a metric run, a figure is shown only when a `get_metric` call succeeded; otherwise the person is shown the tool's refusal in plain words ("That figure is not available: no published source covers that site and period."), because percentages skip the ordinary grounding check (`app/agent/runtime/governed.py`).
- Both resume paths of a clarification card (the new-question button and a subject button) plan the metrics tool alone for a question naming a covered metric.
- The tool's evidence holds the supporting counts only; another metric's figure (units short, short lines) needs its own resolution.
- One word-matching rule everywhere: `metrics.normalise` and the routing's `_plain` remove accents and fold case the same way, and a test keeps them equal.

## Sixth review of step M (Codex, 22 Dec 2026)

- The answer to a metric question is written by code from the metrics tool's results, one line per call with its metric, site, window, source and versions; the model's draft is not shown. A result for 20 December can no longer be reported as 21 December, a draft's "99.9%" never replaces the tool's 91.2%, and a refusal is shown as the refusal however the draft is worded.
- One word rule on every side: accents removed (composed or decomposed), case folded, every run of punctuation, hyphens and underscores one space, so "fill rate (units)" and a decomposed "réserve" match.

## Seventh review of step M (Codex, 22 Dec 2026)

- A metric run has one answer path (`GroundedAgent._governed_result`): the structured results, or the fixed reply "That figure is not available: the metric was not read." when no call was made. The model's prose, cards, tables and charts are never shown, and the ordinary figure check no longer asks the model for a second draft that would not be shown.
- Exact counts are written in full: 1,234,567 lines, never 1.23457e+06.

## Eighth review of step M (Codex, 22 Dec 2026)

- A refused call is shown by its fixed reason only, never with the model's own arguments, which could carry a figure; when some calls are served and some refused, the answer gives the served figures and then "One request was not available: <reason>." The shared output redaction applies to this path too.
- A metric run whose draft made no `get_metric` call gets the one nudge to read it, even when the draft drew a card.

The migrations of step M were changed in place while no server had run them; an upgrade from the last deployed revision (`e5a7c9b1d3f6`) to the head runs both cleanly.

Known limit: the web chat endpoints do not fill the glossary yet; only the Teams channel does.

Nothing in chunk 411 changes what anyone sees: no tool, page or answer reads the dictionary yet.

## Chunk 414 (Gate 2 step N): the source connector boundary

An adapter reaches one source and returns its facts in canonical fields; it never decides which source serves a question.
The code is in `app/services/source_adapters/`.

- `contract.py` holds the types: what an adapter is asked (`SourceRequest`: the trusted tenant, site, places and a validated window), what it returns (`SourceFacts`: canonical fields, freshness and the period it covers), its limits (`SourceLimits`: time, pages, rows, staleness) and its field contract (`FactContract`).
- `run_spec` in `__init__.py` is the one gate every adapter passes, in this order: the time limit, the contract check, coverage of the window, then freshness.
  A read that fails any of them is `AdapterUnavailable` with a stable reason (`timed_out`, `contract_broken`, `no_history`, `stale`, `partial`, `no_vendor_account`, `refused`, `no_adapter`), never a number.
- `canonical.py` holds the fill-rate contract every fill-rate source must keep: the rates are shares from 0 to 1 or none, the counts are whole and add up (short, in-full and unknown lines make the pick lines), and the quantities are not negative.
- `report_from_lines` in `app/services/report_builders/fill_rate.py` applies the builder's one formula to canonical pick lines, so another source supplies lines, never its own arithmetic.

The three adapter kinds:

- `report_builder:fill_rate` (`builder.py`): the WMS builder, backing a builder or database source.
- `database.spec_of(ApprovedQuery)` (`database.py`): a reviewed query with fixed SQL that takes only the trusted tenant, warehouses and window, read in one read-only snapshot through the person's scoped reader, fetching one row over its limit so a cut read is refused as partial.
  No approved query is listed in this build; one is added by review, with its own name and version.
- `vendor_api:pick_lines` (`vendor_api.py`): a read-only vendor API of pick-line events, backing an `api` source only.
  The endpoint, the vendor account and the vendor's site code come from trusted context (`connection_for`), never from a model.
  Pages are followed to the end; a read past 20 pages or 20,000 records is partial.
  Every record is checked (fields, a known status, numeric quantities, the account's site, a time with a zone inside the window) and one record per line id is kept; two different versions of one record refuse the read.
  The response's `as_of` is its freshness (at most 6 hours old) and `history_from` the start of the history it holds.
  No vendor connection is configured, so the adapter answers "no vendor account" until a reviewed connection with credentials from the server's secret store is added.

Examples:

- The owner publishes a vendor mapping for fill rate at Brighton with precedence 0, before the WMS's 1.
  "What was fill rate at Brighton on 18 September?" is answered from the vendor's pick lines by the same tool, formula and metric version, and the answer says "read by vendor_api:pick_lines pick_lines.1, data as of ..."; nothing in the classifier, the agent registry or the orchestrator changed.
- The vendor's data was last updated at 23:50 on 21 December, so a question about the whole of 21 December is refused: "its source has no history for that period".
  There is no silent fallback to the WMS mapping; only the published precedence chooses a source.

Every figure records what it rests on (C6): the metric version, the mapping version, the adapter and its version, and the time of the data.

## First review of step N (Codex, 22 Dec 2026)

- Every source read enforces the person's full scope, company and warehouse.
  An approved query must bind `:warehouses` and `:companies` (the scope's pairs as parallel arrays; a NULL company reads every company) and is refused when built if it does not, because raw SQL does not inherit the scoped reader's filters.
  The vendor is asked for the site and, when the scope holds only some companies of a warehouse, for those companies; a vendor that cannot filter by company is refused before any read (`scope_unenforceable`), and a record of another company refuses the read.
  Example: companies 701 and 702 share warehouse code BRI; a person reading 701 never gets 702's lines in the Brighton figure.
- All pages of one vendor read must come from one snapshot (the same `as_of` and `history_from`); pages of two snapshots refuse the read.
- The time of a read is never shown as the data's age: the WMS builder and approved queries keep no watermark, so the answer says "read at 12:00 UTC"; only a source's own watermark is "data as of".
- A window that has not started is refused before reading (`future_window`: "that period has not started yet"); a closed window must be covered to its end; today is served through the source's watermark, held to its freshness limit.
- A failure of the source is a plain refusal: a connection failure is `upstream_failed` naming only the kind of failure, never its message (it could carry a host or a token), and a malformed response is `contract_broken`.
- A record must keep the definition: a non-empty line id, a known status that agrees with the quantities (PICKED_FULL with 8 of 10 refuses), finite quantities; and each rate must be the one its counts and units give.
- The work is bounded before it is done: an approved query runs inside an outer `LIMIT`, and every vendor record, repeats included, counts against the record limit before it is processed.
- The WMS and the vendor give the same figure and evidence for the same lines through the same metric (tested).

## Second review of step N (Codex, 22 Dec 2026)

- The database adapter binds the scope itself, around the approved query, and a query never binds it: the query takes no parameters and exposes `customer_code`, `company`, `warehouse` and `at`; the adapter keeps only the tenant's rows of the person's (company, warehouse) pairs with `at` in the window (`database.bounded`).
  Example: company 702 shares warehouse BRI and another tenant uses the same codes; a person reading company 701 on 21 December gets 701's two lines only.
- A watermark must reach into the window: one from 23:58 the day before is no coverage of today, never a zero; a watermark more than 2 minutes ahead of our clock is not believed; a vendor record after the response's own `as_of` refuses the read.
- Every vendor page must say whether another follows: `next_cursor` is null on the last page and a non-empty text otherwise; a missing or invalid cursor refuses the read rather than end it early.
- Quantities are finite and not negative in every source (`canonical.pick_line`, shared by the database and vendor adapters), units short can never exceed units expected, and arithmetic on a malformed record stays inside the refusal path.
- Any failure of the vendor's transport (an HTTP client error included) is `upstream_failed` naming only its kind; the metrics tool shows it as "its source cannot answer right now", with no host or credential.
- The transport hands over at most `max_bytes` (5 MB by default) before anything is decoded; a larger body is partial.
- A site may stand for a warehouse with another code (site B is warehouse BRI for company 911): the vendor connection lists the warehouses its account covers, and a scope pair of another warehouse is never read through it.

## Third review of step N (Codex, 22 Dec 2026)

- The vendor is asked for the scope's exact (company, warehouse) pairs (`pairs=701:BRX,701:BRY`, `*` for every company), and a record of any other pair refuses the read; a vendor that cannot filter by pair is read only when the scope is every company of every warehouse the account covers.
- The database adapter tests scope membership with `EXISTS`, so a pair listed twice, or beside "every company" of the same warehouse, never counts a row twice.
- A refusal raised by the vendor's transport keeps none of its words: it becomes `upstream_failed` naming only its kind.
- Quantities are bounded (at most a trillion, in steps of a millionth), and any decimal arithmetic failure is `contract_broken`, never an error that escapes.

## Fourth review of step N (Codex, 22 Dec 2026)

- The vendor's pair filter is a JSON list of `[company, warehouse]` (null for every company), so a warehouse code such as "North, Annex" keeps its meaning.
- Vendor JSON numbers are read as exact decimals, so a millionth shortage on a large line is never rounded away.
- A vendor line is identified by (company, warehouse, line id): line ids are unique within a warehouse only, so L1 at BRX and L1 at BRY are two lines.

## Fifth review of step N (Codex, 22 Dec 2026)

- A share is 1.0 only when nothing was short and 0.0 only when nothing was fulfilled (`fill_rate._strict`): a millionth short of a trillion units is the float just below 1.0, which the answer shows as ">99.9%", never "100%". The contract checks rates with the builder's own `figures`, so the check and the formula cannot drift apart.
- A vendor record is one version of (company, warehouse, line id) with its completion time: a repeat at another time refuses the read.

## Sixth review of step N (Codex, 22 Dec 2026)

- The answer shows "0%" only for exactly nothing: 1 unit picked of 10,000 is "<0.1%", as a millionth short is ">99.9%".
- The contract holds 0.0 and 1.0 exactly: a record claiming 1.0 with one unit short of 10 billion, or 0.0 with one unit picked, is refused; the rounding allowance applies between the endpoints only.

## Chunk 415 (Gate 2 step J, part 1): every governed tool declares its definition

The owner's rule (22 Dec 2026): any tool that produces a governed business answer - a KPI, a count, a list or breakdown, or a business status - declares the dictionary definition it uses.
The classifier proposes what the person wants; the tool resolves and enforces the published definition and refuses when it cannot serve it, with no substitute of its own; the executor checks the tenant, company and site before any source read.

- A tool declares it on its spec (`ToolSpec.governed_definition`): `"resolved"` when it resolves a published key from its input, or a fixed key.
- The executor checks every successful result of a governed tool (`app/agent/capabilities/governed.py`): it must name the definition key and exact published version, and its provenance (source and mapping version); a fixed-key tool must name its own key.
  A result that does not is withheld as an error before the model reads it, so a governed-looking figure without a definition never reaches a person.
- A refusal passes as it is, and a tool that interprets no governed term, such as `get_transaction` (a raw lookup by id), declares nothing and is not checked.

The governed tools today:

- `get_metric`: a published metric's figure.
- `list_metric_rows`: the rows behind a published metric's figure, read with the figure in one snapshot of the same source (`source_adapters.run_rows`, through the same gate as a figure), so the list reconciles to the count at the same grain: the short pick lines behind the short-line count, every pick line behind a rate.
  A source that cannot list is "unavailable" (`rows_not_supported`); no other source or tool is asked in its place.
  The answer for a metric question (step M) is still written from `get_metric` alone; the list tool serves ordinary analytics questions and the weekly review's workers.

Both name the same `definition`, `grain`, `site`, `window` and `provenance` (source, mapping version, adapter, adapter version, data or read time).

Examples:

- Brighton, 18 September: the short-line count is 1, and the list holds that one line (bread, 10 ordered, 8 picked), both naming `short_lines` v1 from the WMS source, mapping v1.
- A person whose company holds no place at the selected site, or a tenant with no covering mapping, is refused before any source is read, although the definition is published: publishing a definition grants no access.

## Review of step J part 1 (Codex, 22 Dec 2026)

- The executor checks the caller's scope itself before a governed tool's code runs: a namespace that serves governed tools declares a check (`Namespace.authorize`), and a governed call in a namespace without one is refused unrun.
  The analytics namespace's check is `metric_tools.authorize` (closed scope, operations data closed, All sites, a site other than the selected one, no warehouse); the tools run the same check again (`_scope_refusal`).
  Example: a future Stock worker tool that forgot the scoped reader still never runs for a London read asked in a Brighton scope.
- The result check takes only a real published version (a whole number from 1, never `true` or "draft") for the definition and the mapping, and a refusal reaches the model with its `error`, `unsupported` and `detail` only: a figure or rows inside a refusal are dropped.
- A list keeps two flags apart: `is_complete` is the source's own (lines with no expected quantity make it false), `is_list_complete` says whether every row is shown.
- The gate checks the rows reconcile with their figure before success: the total is the figure's own count (short lines, or pick lines), no more rows than the total or the limit, and each row a record.

## Second review of step J part 1 (Codex, 22 Dec 2026)

- The executor refuses a scope not cut down to the selected site: a selected site the person does not hold (`not_in_scope`), or a scope still holding other sites with one selected (`scope_not_narrowed`), so two sites' warehouse pairs are never read under one site's label.
  Tested through the real analytics namespace: the tool's code never runs.
- A refusal is known by its `error` key wherever it stands in the result, and always leaves with a non-empty `error` and its `unsupported` reason and `detail` only.
- The executor's refusal keeps its stable reason, so the answer explains it: "That figure is not available: it is asked for another site than the one selected."
- Each listed row must fit its figure, not only the total: a short line must have both quantities and be picked under its order; any line needs a valid picked quantity.

## Third review of step J part 1 (Codex, 22 Dec 2026)

- A complete list must give its figure by the one approved formula (`canonical.rows_problems`): the rows are run through `fill_rate.report_from_lines` and must give the record's short lines and units short (short rows), or every count, quantity and rate (all rows).
  Example: a 90% fill rate beside a complete list of two lines picked in full is refused, and so is a two-unit shortage beside a list showing one unit short.
- Each row is one line of the scope inside the window: unique by (company, warehouse, key), its company and warehouse a pair of the scope, its time with a zone in [start, end).
- A missing row collection is `contract_broken`, never an error that escapes.

## Fourth review of step J part 1 (Codex, 22 Dec 2026)

- A cut list may show no count or quantity above its figure: a one-row preview with three units short beside a figure of two units short is refused.
- Flags must be the ones the facts give: a row's `is_short` must match its quantities (10 ordered, 8 picked is short), and a source's `is_complete` must match its counts (`FactContract.completeness`: no line without an expected quantity).
- A row whose key, company or warehouse is not text (a list as a key) is refused, never an error.

## Fifth review of step J part 1 (Codex, 22 Dec 2026)

- Every list, short-only or not, cut or complete, adds up to no more than its figure in any count or quantity: a short line of 25 ordered beside a figure of 20 ordered in all is refused.
- An empty short flag is valid only for a line with no expected quantity; on a known line it must be the flag its quantities give.

### Chunk 420: every page reads the one fill rate (owner, 22 and 23 Dec 2026)

Home, the all-sites view, the site checks, the Home snapshot (and so the fill-rate watches) and Releases no longer work out fill rate themselves.
They read the fill-rate builder in their own company-limited session (`fill_rate.read_in`, and `fill_rate.series_in` for a figure per day or week in one read), through `exec_home.site_fill_report`, `site_fill_rate` and `fill_rate_series`.
Releases weighs its listed lines with the builder's `line_share` and lists units short per unit kind from each line's own unit.
Example: Brighton orders 10 milk, 10 bread and 1 KG of cheese and picks 12 milk, 8 bread and 0.5 KG; every page now shows 76.7%, where Home showed 97.6% because the extra milk covered the missing bread and the kilograms were added to the eaches.
A page whose settlement rules were edited shows no fill rate rather than one by other rules, and the snapshot a watch reads remembers the pick lines it counted, not a sum of units.
Each page read opens a short read-only REPEATABLE READ session with the page's own data scope (`fill_rate.snapshot_like`), so the definition check and the read see one snapshot.
Releases builds its delivery and customer tables over every line of each window (`app/services/teams/releases_figures.py`): three grouped reads in one snapshot after the rule check, each line labelled with its item's unit and its delivery's customer as they were when it was picked, so membership, counts, units short and fill rate never come from the newest 40,000 listed rows, and a delivery that moved customers mid-week keeps each line under the customer it was picked for.
When the settlement's rules are refused, those tables fall back to the listed rows with fill rate and units short withheld, and the chronic-items table (units short over short lines only, per unit kind) withholds its shortages too.
The whole page (listed rows, baselines and every window's tables) is read in one snapshot with the page's scope, so no two figures on it come from different moments.
The Lines tile and the outcome split count every line of the window; a line with no expected quantity is "unassessed", and a delivery of only such lines is never called complete.
An incomplete delivery names the customer its short lines were picked for, and its last activity is its latest `finished_at` where the settlement keeps one.
The tiles say when the feed and the charts, which still come from the listed rows, show only the window's newest lines.
Every fill-rate page and watch card words a share with `fill_rate.percent_text`: "100.0%" only when exact, ">99.9%" just under it.

### Chunk 421: the web Pick releases page reads the checked figures (owner, 23 Dec 2026)

`GET /api/v1/analytics/pick-releases/figures?start&end` (with the optional chips `site`, `transaction`, `picker`, `item` and `customer_name`) returns the same figures the Teams Releases page shows: the window's totals (fill rate, units short per unit kind, lines and how they ended, unassessed included), the delivery and customer rows, and the units short per item and unit kind.
It reads every line of the window in one snapshot with the person's company scope, checks the fill-rate rule first, and takes each line's unit and customer as at its own time (`app/api/v1/pick_releases.py`, `app/services/teams/releases_figures.py`).
A refused rule returns `withheld: true` and no figure, so the web page never shows a figure Teams refuses.
The web page keeps its own feed, charts and filter chips; a customer chip filters by the customer each line was picked for, and leaves the item shortages empty because that read has no customer.

### Chunk 422: delivery performance (owner, 22 and 23 Dec 2026)

Each closed delivery takes the at-risk rules' plain word with the site's own held allowance (`analytics_at_risk.model.category_for`): fine (on the van before the route's usual ready time plus the allowance), held (on the van and complete, but later than that, or loaded or picked late), missed (the van went without it) or unknown (the board lost sight of it).
Two figures are drafted over the judged deliveries, fine plus held plus missed: `deliveries_on_time` (fine of the judged) and `deliveries_went` (fine and held of the judged); unknown deliveries are counted beside them, never in them.
Example: Brighton's week of 104 fine, 25 held and 14 missed, with 3 unknown, reads on time 72.7% and went 90.2%.
The builder is `app/services/report_builders/delivery_performance.py` (`delivery_performance.1`), served through the adapter `report_builder:delivery_performance` (`app/services/source_adapters/delivery_builder.py`), whose contract holds each rate to its counts.
To serve them, a Data Publisher publishes the two drafts and, per customer, a source with that adapter and a mapping for each, as for fill rate.

Open follow-up from the review of chunk 422: the page site filter (`with_site` in `app/services/teams/sites.py`) takes a site's id for its warehouse code, while the report builders resolve the site's own pairs.
They select the same rows while every site stands for one warehouse of the same code; check that on each installation before rollout, and make the page filters read the resolved pairs before any site stands for another code or several warehouses.

### Chunk 422 part 2: the Deliveries band and Home's on time

The Deliveries page row carries each window's delivery performance (`performance`, contract 3.62), drawn as a band above the tiles: on time, went, the counts, the unknown deliveries and the worst route.
Home, the all-sites view and the site checks read their on-time figure from the same builder.
Two release-note changes follow: on time now uses the site's held allowance (60 minutes unless set) instead of none, and Home and the all-sites view count a departure by its own time inside the window, so no departure is counted in both the last seven days and the seven before (at a 15:00 split, a 10:00 van falls in the earlier week and a 16:00 van in the later one).
The two weeks compared are read together, so an allowance edited between them never shows as a change.
Example: a Brighton delivery loaded 40 minutes after the route's usual ready time used to count as held on Home; it now counts as fine, as it already did on the at-risk board.

### Chunk 423: handheld offline (owner, 23 Dec 2026)

The builder is `app/services/report_builders/handheld_offline.py` (`handheld_offline.1`), with the Scanners page rules of `scanner_timeline.py`: a scanner is cut off during a run of calls the WMS never answered, inside one app run, so time switched off or logged out never counts.
A gap during which three or more scanners were cut off at once is a site-wide outage: it is reported as an outage and counts toward no scanner.
Two figures are drafted: `handhelds_offline_minutes` (the scanners' own cut-off minutes added up) and `handhelds_site_wide_outages` (outages, overlapping gaps joined), served by the adapter `report_builder:handheld_offline`.
A scanner's check is due when its own cut-off time in the window reaches 60 minutes, or it has 3 or more own gaps (owner Q1 c); the weekly review then proposes "Check handheld H07".
A site whose scanners never sent telemetry has no figure: "no handheld telemetry yet", never 0.
Example: H07 alone cut off 09:12 to 09:40 is 28 minutes; H02, H05 and H07 cut off together 14:05 to 14:15 is one outage of 10 minutes and adds nothing to H07.
Telemetry lines are read by whoever may see their site, from every company there (owner, 23 Dec 2026), because a scanner moves between companies but stays at its site.
