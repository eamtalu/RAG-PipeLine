# Data sources, the business model (ontology) and how the agent finds things

Status: DRAFT for the owner's review, written 29 Nov 2026. Nothing is built from this until it is approved.
It extends the approved agent architecture of 9 Nov 2026 in [`esmart-agent-architecture.md`](esmart-agent-architecture.md); it does not replace it.
Sections 5 and 13 of that document already decide connectors, the single query model and document search; this document adds the business model, the choice of sources per question, access for any source and the way a source is registered.
It was written from a read of the code as it was on 29 Nov 2026 (backend `cccbf0f`) and of current research on semantic layers and ontologies.

## The question

The owner asked on 29 Nov 2026:

- Should an ontology, or an automatically built ontology, sit between the agent and the data?
- More sources may come: a fleet or transport database, an asset source, unstructured documents.
  They may be copied into our Postgres, stay in another database, or live in a vector database.
- The agent and the automation (routines, watches, advisories) should be able to search intelligently wherever the information is.
- How is a new data source registered?
- The result must scale and stay easy to manage.

## Answer in short

1. Yes to a business model that says what the business things are and how they connect across sources. That is what "ontology" usefully means here.
2. It is small, stored as rows in Postgres, and every entry is approved by a person. It is not a graph database and not a formal ontology language.
3. "Auto" is used only to propose entries when a source is registered. A person accepts, changes or rejects each proposal. Nothing guessed becomes live by itself.
4. A new source is added by configuration when its type is already known, and by one connector package when its type is new.
5. The agent no longer receives every tool on every question. It first finds which business things a question is about, then loads only the tools of the sources that know them.

## What exists today (facts from the code, 29 Nov 2026)

Already built as registries, so they extend without redesign:

- Tools: `ToolSpec`, `Namespace`, `ToolRegistry` in `app/agent/capabilities`. A profile (YAML) lists the namespaces it offers.
- Measures: `MetricDefinition` rows in `analytics_metrics`, lookups in `analytics_lookups`, and the semantic catalogue in `app/services/analytics/catalog.py`.
- Access: one rule per table in `app/services/scoped_data/registry.py`; a table with no rule is refused; database policies are generated from the same list.
- Guards: every figure in an answer must appear as a number in a data tool's result (`app/agent/presentation/evidence.py`).
- Model providers behind one router (`app/agent/router`).
- A `VectorStore` factory with pgvector, qdrant and pinecone behind it.

Decided on 9 Nov 2026 but not built yet (roadmap stages 4 and 6 of the approved design):

- `connector_configs`: one row per customer and source.
- `DataQuery`, `DataResult`, `Catalogue`: one query model for every structured source.
- `documents.search` with a customer column on every passage.
- The offered tools filtered by the customer's enabled sources and by their health.

What assumes the WMS is the only source:

- The fact table and the settled rows have WMS column names (`item_number`, `warehouse`, `transaction_name`).
- `MetricDefinition.source` accepts two values only, both from the log pipeline.
- The site rule assumes a warehouse or company-and-warehouse column.
- The things a person can watch are a fixed tuple (`delivery, route, location, zone, product, measure`) with code per kind in about ten files.
- The agent's instructions, its topic gate and its decline text are worded for a warehouse.
- Every model call carries all 38 tools of the profile: about 40,000 characters of tool descriptions plus 11,300 of instructions.
- The tool registry is put together by hand in two places (`app/teams_consumer.py:66`, `app/api/deps.py:41`).
- The stored document passages have no customer column and their search has no access check; no agent uses them.

What the approved design does not cover, and this document adds:

- A model of the business things that is shared by all sources, so a question can cross from one source to another.
- Choosing sources per question, not only per customer.
- Site-level access for a source that has no "warehouse" column.
- How proposals from automation are used safely when a source is registered.

## What the research says (read 29 Nov 2026)

- A governed semantic layer makes answers markedly more reliable, and with one in place the choice of model matters much less (a 2026 paired benchmark over three models, arXiv 2604.25149).
- A semantic layer says how to calculate; an ontology says what things are and how they relate. Sources that compare them recommend having both, the ontology for reasoning across sources and the semantic layer for the numbers.
- Ontologies built by a model alone need a person's check: models misjudge scope and are inconsistent between runs (arXiv 2602.01276, 2509.00140 and others). They do speed the work up when a person reviews.
- Caveat: much of what is published is vendor writing or unreviewed preprints. There is no agreed benchmark for questions across several sources. So the design below is conservative: nothing in it depends on an unproven technique.

## The design

### Tier 1 - Overview

```
┌──────────────────────────────────────────────────────────────────────────┐
│ CHANNELS and GATEWAY (as approved): Teams, web, routines, watches        │
└───────────────────────────────────┬──────────────────────────────────────┘
                                    ▼
┌──────────────────────────────────────────────────────────────────────────┐
│ RUNTIME  1. find: which business things is this about?                   │
│          2. load only the tools of the sources that know them            │
│          3. answer, with every figure checked against a tool result      │
└───────────────────────────────────┬──────────────────────────────────────┘
                                    ▼
┌──────────────────────────────────────────────────────────────────────────┐
│ BUSINESS MODEL (new; rows in Postgres, approved by a person)             │
│   things: Site, Delivery, Route, Product, Location, Worker,              │
│           Vehicle, Trip, Asset, Document                                 │
│   links:  Delivery is on Route · Trip serves Route · Worker uses Asset   │
│   bindings: which source holds which thing, under which key              │
│   measures: the metric registry that exists today                        │
│   access:  how each binding's rows map to a site                         │
└──────────┬───────────────┬──────────────────┬───────────────┬────────────┘
           ▼               ▼                  ▼               ▼
┌────────────────┐ ┌───────────────┐ ┌────────────────┐ ┌────────────────┐
│ analytics      │ │ sql           │ │ api            │ │ documents      │
│ connector      │ │ connector     │ │ connector      │ │ connector      │
│ (WMS history)  │ │ (a database)  │ │ (live system)  │ │ (passages)     │
└───────┬────────┘ └──────┬────────┘ └───────┬────────┘ └───────┬────────┘
        ▼                 ▼                  ▼                  ▼
   our Postgres      fleet or asset     Webfleet API,      pgvector today,
                     database           M3 live            another store later
```

| Part | Depends on | Responsibility |
| --- | --- | --- |
| Runtime | Business model, tool registry | Find the things, load the right tools, answer, check figures |
| Business model | Access records | The things, their links, where each lives, who may see it |
| Connector kind | Its source type | Code, once per type: connect, describe, query or search, health |
| Connector instance | A connector kind | Configuration, once per customer and source: where, with which credential, what is allowed |
| Source | Nothing of ours | Stays as it is; read-only for us unless an operation is declared |

### The business model: the ontology, kept small

Four kinds of rows, each with a version and an "approved by":

- Thing types.
  A name, a label, the words people use for it, and what identifies one.
  Example: `Vehicle`, also called "van", "truck", "reg"; identified by its registration.
- Links between thing types.
  Example: "a Trip serves a Route on a day", "a Delivery is on a Route", "a Worker uses an Asset".
- Bindings.
  Where a thing lives in a source, and which fields carry its key, its label and its site.
  Example: `Vehicle` is bound to table `vehicles` of the fleet source, key `reg_no`, site from `depot_code`.
  Example: `Delivery` is bound to the at-risk deliveries of the analytics source, key `delivery_number`, site from `warehouse`.
- Measures.
  The metric registry of today, with one change: a measure names the binding it is calculated over, not a hard-coded source.
  Example: "km driven" over fleet trips; "units short" over pick releases.

Why rows in Postgres and not a graph database:

- The questions seen so far need one or two steps across links: "why was delivery 33330 late" goes Delivery to Route to Trip.
  A table of links answers that with two lookups.
- Rows can be reviewed, versioned, tested and limited by customer with what exists.
- A graph database becomes worth its cost when questions need many steps over millions of links, which nothing here does.

### Access for any source

- A binding must say how its rows map to a site, or that it is for people with all sites only, or for one capability. A binding without that is not offered, as an unclassified table is refused today.
- The site rule is generalised from "warehouse column" to "the binding's place fields".
  Example: fleet rows carry `depot_code`; the customer's site table maps depot `BN1` to site Brighton, as it maps a WMS warehouse today.
- Documents carry customer, site and category on every passage, and the filter is applied before the search result is returned.
  Example: a Brighton supervisor's search never returns a passage tagged London.
- A live connector uses the customer's own read-only credential, and the same rule filters what comes back.
- Everything else of program step 1 holds unchanged: the model never names the customer, and a closed table is reported, not silently skipped.

### How the agent finds things: three generic tools

These replace "know every tool up front":

- `find(text)`: resolves words to things the asker may see, across all enabled sources.
  Example: "33330" returns Delivery 33330 (analytics) and the Trip that carried it (fleet).
  Example: "ginger" returns Product GINGER 104568 and two documents that mention it.
  It runs over an index of keys and labels, kept per binding, plus the document search.
- `describe(thing)`: the fields, measures, links and tools available for one thing type, from the catalogue of the sources bound to it.
- `related(thing, id, link)`: follows one link across sources, by the keys the bindings declare.
  Example: `related(Delivery, 33330, "carried by")` returns the fleet trip of that route and day.

Then the three tool families of the approved design do the reading:

- `data.query(DataQuery)` for structured data, returning `DataResult`.
- Typed operations for a system's own actions and lookups.
- `documents.search` for passages, returning citations.

### Choosing tools per question

- Today all 38 tools travel with every model call.
- Step 1 of a run becomes a cheap routing step: match the question's words against the thing types, their other names, and each source's one-line description; when that is not clear, one small model call decides.
- Step 2 loads the tools of the chosen sources plus the generic ones.
  Example: "which products were short today" loads the analytics tools only.
  Example: "why was delivery 33330 late" loads analytics and fleet.
  Example: "what does the contract say about late deliveries to Hove Deli" loads documents.
- The agent can ask for more with `describe` when the first choice was too narrow.
- This is also the answer to the token cost found in the 14-day review of 29 Nov 2026 (80,000 tokens for a plain answer).

### Where "auto" is used: proposals at registration

- When a source is connected, a profiling job reads its catalogue and a sample, and proposes:
  - which tables or collections are which thing type,
  - which fields are keys, labels, the site, times and measures, with units,
  - which links to existing things look possible, with the share of rows that actually match.
- A person sees each proposal with its evidence and accepts, changes or rejects it.
  Example: "`depot_code` matches your site places in 98% of rows: use it as the site?".
  Example: "`trip_km` is a number between 2 and 310: register as a measure in km?".
- Accepted proposals become rows of the business model with the approver's name. Rejected ones are kept so they are not proposed again.
- For documents the same idea tags passages with the things they mention, as the existing `chunk_entities` table was started for.
- A source is not offered to the agent until its golden questions pass.

### Registering a new data source: the steps

1. Is its type known?
   A Postgres or SQL Server database uses the `sql` kind; a REST system needs an `api` kind package for that system; files use `documents`.
   A new kind is code, written once: connect, describe, query or search, health.
2. Create the instance.
   An Admin screen or endpoint: kind, address, credential (kept in the secrets store), and whether it is copied in, read live, or both.
3. Test it.
   The connector connects and reads the catalogue; the Admin trims what may be read at all.
4. Review the proposals.
   Thing types, keys, site mapping, measures and links, each accepted or changed.
5. Choose history or live.
   Anything to trend, forecast or watch is copied into our Postgres in small batches; current state is read live.
6. Write 5 to 10 golden questions for it and run them.
7. Enable it for the customer.
   Its tools are offered, its things show up in `find`, and a topic appears in Ask.

Example, a fleet database:
the `sql` kind exists; an instance row points at it; proposals bind `vehicles` to Vehicle and `trips` to Trip with `depot_code` as the site and a link from Trip to Route by route code and day;
trips are copied every few minutes; five questions such as "how many km did BRI01 drive yesterday" pass; the customer is enabled.
No change to the runtime, the guards or the screens.

### Storage: it does not matter to the agent where data lives

- The connector hides it. Copied into our Postgres, read from another database, or searched in a vector store: the agent sees `DataResult` or citations either way.
- Default: structured history in our Postgres; passages in pgvector.
- A different vector store is a setting of the documents connector, because the `VectorStore` factory already has three behind it.
- A source too large or too live to copy stays where it is behind a live connector.

### Automation uses the same model

- A watch, a routine and an advisory agent point at a thing type through its binding, not at a hard-coded kind.
  Example: "watch vehicle BN21 XYZ" works once Vehicle has a binding with a status, without a new watch kind in ten files.
- This is a later phase: it means moving the watchlist's per-kind code behind the binding.

## In depth 1: one request, and every place access is enforced

The example runs through the whole document: Antoni is a Supervisor with the site Brighton.
He asks in Teams: "Why was delivery 33330 late?".
The customer has three sources enabled: the WMS history (analytics), a fleet database (sql) and contracts (documents).
Each step says whether it runs today (LIVE) or is added by this design (NEW).

1. The edge proves who is asking. LIVE.
   - Teams gives the page a sign-in token; the edge checks it and reads the person's id and their Microsoft directory.
   - The directory is mapped to the customer `tmp-live`. The customer never comes from the question or from the model.
2. The backend loads his access record. LIVE.
   - Role Supervisor, site Brighton, what the role may do (`ask`, `run_actions` and so on).
   - "May he ask at this site" is decided here. A person with no record, or asking for London, is refused before any model call, and the refusal is audited.
3. Admission. LIVE.
   - His hourly limit and the customer's limit on runs at the same time. A refusal costs nothing.
4. His data scope is built once and frozen for the run. LIVE.
   - Brighton is resolved to the places it stands for, for example company 915 with warehouse BRI.
   - NEW: the same scope also carries the place values of the other sources, for example depot `BN1` for fleet, taken from the customer's site table.
   - The run cannot change its own scope, customer or deadline.
5. Guards on the question. LIVE.
   - A check for attempts to manipulate the agent, and a check that the question is in scope for the product.
6. Routing: which sources does this question need. NEW, see "In depth 2".
   - Result: Delivery 33330 (analytics), linked to a Route and a Trip (fleet). Sources chosen: analytics and fleet. Documents are not loaded.
   - Routing can only narrow. It never grants anything: a source the person may not read is not in the list the router chooses from.
7. Every tool call is filtered by the scope, in code the model cannot reach.
   - LIVE for our own tables: the session adds his customer and his places to every select of a classified table; a table with no rule is refused; a table closed to him is reported in the trace.
   - LIVE as a second lock: the agent's database user (`rag_agent`) has row policies generated from the same rules, so a forgotten filter in code still reads only his customer's rows.
   - NEW for a copied source: its tables get a rule from their binding (place field `depot_code`), so the same session filter applies.
   - NEW for a source read in place: the connector adds the same filter to the query it builds, using the customer's own read-only credential and the list of tables an Admin allowed. The model never writes the query and never names the customer.
   - NEW for documents: every passage carries customer, site and category; the filter is applied before a passage is returned.
8. Links across sources are followed by code. NEW.
   - `related(Delivery, 33330, "carried by")` reads the route and day from the analytics row, then the fleet trip with that route and day, each read under step 7.
   - The model receives two results, each marked with its source. It does not join anything itself.
9. Checks on the answer. LIVE, extended.
   - Every figure in the answer must appear in a tool result of this run; a total must come from a tool.
   - NEW: each figure is tied to the source it came from, so the answer can say "picked 09:10 (WMS), van left 10:25 (fleet)".
10. The record of the run. LIVE, extended.
    - The trace stores who, role, scope, tools, tables read, tables closed, the guards' results and the cost.
    - NEW: it also stores the route (which sources and why) and the business model version that was used.
    - An action that changes something is confirmed by the person and written to the audit table, as today.

What Antoni cannot do, and where it is stopped:

- Ask about London: step 2 refuses, or the filter of step 7 returns nothing and the answer says it is outside his sites.
- Reach a fleet table nobody mapped: it has no binding, so it is not offered (step 6) and refused if called (step 7).
- Read a contract tagged for another site: filtered in step 7 before the search result exists.
- Make the model widen his access with clever wording: the scope was frozen in step 4 and is applied in code in step 7.

### Data governance: who owns each rule

| Rule | Where it lives | Who changes it | Record kept |
| --- | --- | --- | --- |
| Who a person is, role, sites | Access records | An Admin in Teams | Audit event |
| What a role may do | Capability matrix per customer | An Admin | Audit event |
| Which places a site stands for | Site table | An Admin | Audit event |
| Which sources a customer has | `connector_configs` (NEW) | An Admin, with a test | Audit event, health history |
| What may be read from a source at all | The instance's allow-list (NEW) | An Admin | Version of the instance |
| What a thing or measure means | Business model rows (NEW) | The approver of proposals | Version, approved by, date |
| How a binding's rows map to a site | The binding (NEW) | An Admin only | Version, approved by |
| Credentials | The secrets store | An Admin; never shown again | Rotation date |
| What the model is sent | Tool results after the filter, with sensitive arguments redacted in traces | Code review | Trace |

Two rules of governance that hold everywhere:

- Meaning and access are separate. A proposal about meaning ("`trip_km` is a measure in km") can be approved by the developer; a proposal about access ("`depot_code` is the site") needs an Admin, because it decides who sees which rows.
- Nothing is offered until it is approved, and what is approved is versioned, so an answer of last week can be explained with the model as it was last week.

## In depth 2: routing among data sources

Routing answers one question: which sources' tools does this run get.
It happens in three layers, from slow-changing to per-question.

### Who does the routing: code, not the answering agent

- The router is a piece of the runtime, ordinary code, that runs before the answering agent is started.
- The answering agent (the model that calls tools and writes the answer) never chooses its own tool list. It is started with the list the router made.
- A model is used in routing only as a helper for an unclear question, and only to pick names from a fixed list that the first two layers already cut down. Its answer is checked against that list by code.
- Why not let the agent choose from everything, as today: every call would carry every source's tools (cost), a wrong pick would be invisible (no record of why), and the same question could take a different path each day.
- Why not one agent per source with a manager agent on top: it multiplies model calls and makes the figure check and the trace harder. It becomes worth it only when a source needs long work of its own, and the router can then start such an agent as one of its targets without changing the layers above.
- Decided by the owner on 29 Nov 2026: every improvement, including new names and routing examples, is approved by a person.

Layer 1, the customer: which sources exist. Configuration.

- Only instances that are enabled for the customer and passed their last health check.
- A source that is down is left out, and the answer says so ("fleet data is not reachable right now") when the question needed it.

Layer 2, the person: which of those he may use. Access.

- A binding the person's scope cannot read at all is removed, for example an asset register for Admins only.
- So the router never chooses from something the person may not see.

Layer 3, the question: which of those it needs. Four steps, the cheap ones first.

1. Things named in the question. No model.
   - Words and numbers are looked up in an index of keys, labels and other names, built per binding and limited to the person's scope.
   - "33330" matches Delivery 33330. "BRI08" matches Route BRI08. "BN21 XYZ" matches a Vehicle.
   - Each match brings its thing type, and the thing type brings the sources bound to it and to its links.
2. Words for kinds of things and measures. No model.
   - "van", "trip", "km" belong to Vehicle and Trip, so fleet. "short", "picked", "fill rate" belong to WMS measures. "contract", "policy", "agreed" point to documents.
   - Matching is by the other names stored on thing types and measures, and by closeness of meaning to each source's short description.
3. If steps 1 and 2 agree and are confident, routing is done.
   - "Which products were short today" gives analytics with high confidence and no model call.
4. If not, one small model call decides.
   - It sees the question and one short card per allowed source (what it holds, its things, three example questions), about 60 words each.
   - It answers with a list of sources from a fixed list and one sentence why. It cannot name a source that is not on the list.
   - "Why was delivery 33330 late" gives analytics from step 1; the word "late" and the link Delivery to Trip make the model add fleet.

What the run then receives:

- The generic tools (`find`, `describe`, `related`, the presentation tools).
- The tools of the chosen sources only. The `source` argument of `data.query` lists only those.
- The route itself is written to the trace: things found, sources, confidence, reason.

When the first choice was too narrow:

- The agent may ask once for another source by calling `describe` on a thing of that source. The runtime adds that source's tools if layers 1 and 2 allow it, and records a "widened" event.
- A widened run is the main signal that routing needs to improve; see "In depth 3".

Follow-up questions:

- "And which driver was it?" has no thing in it. The route of the previous turn in the same conversation is the starting point.

When two sources hold the same fact:

- The measure says which source is its record. "Units picked" is the WMS; "km driven" is fleet. The agent is not left to choose.

Automation does not route at run time:

- A routine stores its route when it is made, so its 08:00 run uses the same sources every day and a change in routing cannot silently change a report.
- A watch points at one thing through its binding; there is nothing to route.

Three questions, traced:

| Question | Steps 1 and 2 find | Model call | Tools loaded |
| --- | --- | --- | --- |
| Which products were short today? | measure "short" (WMS) | no | generic, analytics |
| Why was delivery 33330 late? | Delivery 33330 (WMS), link to Trip (fleet) | yes, confirms fleet | generic, analytics, fleet |
| What does the Hove Deli contract say about late deliveries? | Customer "Hove Deli", word "contract" | no | generic, documents |

## In depth 4: governing a new business source (fleet, assets)

A source of another business area is governed by the same three questions as the WMS data, answered when it is registered and enforced on every read.

1. Which site does a row belong to? The binding's place fields.
   - Fleet: `depot_code` BN1 is Brighton. Assets: `home_site` BRI is Brighton.
   - A table with no site, such as a list of vehicle types, is marked "all sites only" or "shared reference", as tables are today.
2. Which kind of data is it? Its category.
   - The scope already carries data categories (`DataScope.categories`, today only `operations`); the code says other categories arrive with their capabilities.
   - Recommended design (the owner asked on 29 Nov 2026 for the best approach for accuracy, manageability and scale; not yet confirmed):
     - A short fixed list, the same for every customer: `operations`, `people`, `finance`. A free list per customer would be impossible to test and to explain.
     - The category is set per field, not per table, when the source is registered. A trips table is `operations`; its `driver_name` field is `people`; an asset's `purchase_price` is `finance`.
     - A field nobody classified is treated as closed. Safe by default: forgetting to classify hides data, it never shows it.
     - A category is opened for a role by a capability in "What each role can do" (`view_people_data`, `view_finance_data`), next to the capabilities that exist. `operations` stays open to everyone who may ask.
     - The site rule and the category apply together: Brighton trips, without the fields of a closed category.
   - Accuracy rule: a closed category hides fields, never rows. Counts and totals are the same for everyone who may see the site, so two people never get different numbers for the same question; one of them just does not see the driver's name.
     Example: "how many trips did Brighton run yesterday" is 42 for the Supervisor and for the Ops manager; "who drove BRI08" answers the Ops manager with the name and tells the Supervisor that driver names are not open to his role.
   - The answer says when something was left out for this reason, so a missing name is never mistaken for missing data.
3. May this source be used at all by this customer and role? The instance and its allow-list.
   - Only tables and columns an Admin ticked when the source was tested can be read. A column can be left out or masked, for example a driver's phone number.

What else the registration records, per source:

- An owner on the customer's side who answers for the data.
- How fresh it is supposed to be, checked by the connector's health check; a stale source is said to be stale in the answer.
- How long copied rows are kept.
- What changed: a column that disappears or changes type switches its bindings off and raises a finding, instead of giving wrong answers.
- Every read is in the trace with the source, the tables and the scope, so "who saw what" can be answered for fleet and assets as for the WMS.

## In depth 3: how the agent layer improves itself

"Self-evolving" here means: the system notices from real use where it is weak, proposes a specific change, proves the change on recorded questions, and only then applies it.
It does not mean that the agent rewrites its own rules while running.

The loop has four parts.

1. Signals, collected on every run.
   - LIVE: rounds, time, tokens, repeated tool calls, a redraft, figures withheld, a timeout, tables closed to the asker.
   - NEW: the route and whether the run had to widen it; a thumbs up or down linked to the run; the same person asking nearly the same question again within a few minutes, which usually means the first answer was not good.
2. Findings, once a night.
   - LIVE as a tool for the developer: `scripts/trace_review.py` ranks what went wrong over a period.
   - NEW: it runs by itself and groups runs that failed for the same reason.
3. Proposals, each a small typed change with its evidence.
   - Another name: "14 questions said 'van' and none reached Vehicle: add 'van' as another name of Vehicle".
   - A routing example: "questions about 'late' deliveries needed fleet in 9 of 11 runs: add an example to the fleet card".
   - A tool description: "the table tool was called 9 times in one run: add the limit to its description".
   - A measure: "people asked for 'logins per user per day' 16 times and it took 6 rounds: register it as a measure so one call answers it".
   - A golden question: "this answer got a thumbs up: keep the question and its figures as a test".
   - A link: "delivery number appears in fleet `jobs.ref` in 97% of rows: propose a link Delivery to Job".
4. The gate, before anything changes.
   - The proposal is applied to a copy of the configuration and the recorded questions are replayed: the golden questions and the runs that caused the proposal.
   - It passes only when the failing runs improve and no golden question gets worse.
   - A person approves it. The change gets a version, as prompts already do (`profile_version` in every trace).
   - After it goes live the same signals are watched; if withheld answers or widened routes go up for that version, it is rolled back to the previous version.

What may change in which way:

| Kind of change | Can it affect who sees what | Who approves |
| --- | --- | --- |
| Other names, routing examples, golden questions | No. Routing only narrows, and every read is still filtered | The developer; a candidate for automatic approval later |
| Tool descriptions, instructions, new measures, links | No, but it changes answers | The developer, after the replay |
| Bindings' place fields, allow-lists, access rules, site mappings | Yes | An Admin only, never proposed for automatic approval |

Limits that keep it safe:

- What is learned stays with its customer. Only changes that contain no customer data, such as a better tool description, apply to everyone.
- A person's own memory stays as decided on 9 Nov 2026: explicit, personal, off by default per customer.
- The master plan of 25 Nov 2026 says that nothing changes the agent without a person's decision. This design keeps that; automatic approval of the first row of the table is a later option the owner would have to choose.

## Related work looked at: NVIDIA Auto Ontology (read 29 Nov 2026)

The owner asked whether NVIDIA's open-source Auto Ontology (`github.com/NVIDIA/auto-ontology`, first released 1 Nov 2026, v1.3.0 of 24 Nov, Apache-2.0) can help.
Read: its README and its architecture, authentication and MCP documents. Not tried yet.

What it is:

- A server, not a library to import: FastAPI and LangChain, a Next.js web app, Postgres 17 with pgvector.
- Stage one, generate: it reads a database's catalogue (tables, columns, keys, views, query history where available) and has a model write terms with descriptions and other names, column mappings, join links confirmed against the data, and metrics as SQL under a term.
- Stage two, answer: a model writes SQL in a tool loop; the SQL is checked against the catalogue for table and column names and run read-only with a timeout.
- People can certify entries, but certification is a label: its documents say it does not change what the agent retrieves, so drafts are used before review.
- Eleven SQL engines (PostgreSQL, MySQL, Snowflake, BigQuery, Databricks, Trino and others). SQL Server, documents and APIs are not listed.
- Any OpenAI-compatible model endpoint can be set; NVIDIA's own are the default.
- Access is by role (Viewer, Admin) and by owner of an entry. Row-level access, customers kept apart and site rules are not described.

What matches this design:

- Its objects are the same four ideas under other names: Concept (thing type), Mapping (binding), Relationship (link), Metric (measure), plus Certification (approved by).
- Its first stage is what this document calls proposals at registration, already written and tested on eleven engines.
- It stores in Postgres with pgvector, as we do, and can export and import its model as YAML.

What does not fit:

- The model writes the SQL. Decision 3 of the approved architecture forbids that, and our figure check depends on typed tool results.
- An entry is used before a person approves it. Here nothing is offered until approved.
- No site-level access and no separation of customers, which program step 1 exists to guarantee.
- It needs its own web app and a newer Postgres than the server runs; it is four weeks old with over a hundred open issues.

Conclusion:

- Do not put it between the agent and the data.
- Consider it for one job in phase C: run it beside the product against a new source to produce the draft terms, mappings and links, export them, and feed them into the review step of this design. That could replace writing our own profiling job.
- Before relying on it, a trial on a copy of the WMS tables should answer: how good are its drafts on our data, can it run with the model we use, and what it sends to the model (catalogue only, or sample values too).

## Phases

Each phase ships on its own and has a test that says it is done.

- A. Prepare, with no new source.
  One place that composes the tool registry; routing per question; `DataResult` for today's tools.
  Done when the golden questions stay green and a plain question costs clearly fewer tokens.
- B. The business model.
  The four kinds of rows; today's things (Site, Delivery, Route, Product, Location, Zone, Worker) entered as the first content; `find` and `describe` over them.
  Done when the watchlist search and Ask resolve a thing through it with unchanged answers.
- C. Sources as configuration.
  `connector_configs`, the `sql` kind, the generalised site rule, the proposal step.
  Done when a sample second database is added without touching the runtime.
- D. Documents.
  Customer, site and category on every passage; `documents.search` with the access filter and citations.
  Done when a site-limited person cannot retrieve another site's passage.
- E. Links across sources and automation over bindings.
  `related`; watches and routines on any bound thing.
  Done when "why was delivery X late" answers from two sources with each figure traced to its source.

## What not to build, and when to think again

- No graph database, no RDF or OWL. Think again when questions need many steps over very large link sets.
- No ontology that activates itself. Think again never for access rules; for meaning only with a strong test set per source.
- No free-form SQL from the model. This stays as decided on 9 Nov 2026.
- No separate query engine across databases (for example Trino). Think again when several large sources must be joined without copying.
- No separate semantic-layer product. Think again when a second consumer (a dashboard tool, an export) needs the same measures.

## Risks

- The business model becomes a second place to keep in step with the code.
  Answer: bindings are checked against the live catalogue at start-up and in the health check; a binding to a field that is gone is switched off and reported.
- Routing picks the wrong sources and the answer is thin.
  Answer: the agent can widen with `describe`; the trace records the choice; a golden question per source guards it.
- Proposals are accepted without thought.
  Answer: each shows its evidence and its match rate; access-relevant ones (the site mapping) need an Admin.
- More sources, more cost per question.
  Answer: routing keeps the tools small; copied history keeps queries local and fast.

## Decisions the owner needs to take

1. Is the business model as rows in Postgres, approved by a person, the direction? (recommended: yes)
2. Is phase A started now, since it needs no new source and also cuts the cost found in the 14-day review? (recommended: yes, after the two small agent fixes)
3. Who approves proposals: an Admin of the customer in the app, or the developer only at first? (recommended: the developer at first, an Admin later)
4. Should this document replace or sit beside `docs/esmart-agent-architecture.md` in the backend repo once approved? (recommended: a new section in that document, so there is one architecture)
