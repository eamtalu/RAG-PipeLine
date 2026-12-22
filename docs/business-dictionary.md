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
PYTHONPATH=. venv/bin/python scripts/business_dictionary.py approve fill_rate 1 --as <object id>
PYTHONPATH=. venv/bin/python scripts/business_dictionary.py publish fill_rate 1 --as <object id>
```

### What the code proposes

`app/services/business_dictionary/seed.py` holds two drafts, `fill_rate` and `lines_in_full`, both computed by the fill-rate builder (chunk 410).
They stay drafts: whether fill rate may add units of different kinds (EA, KG, CS) is the owner's open question, parked on 22 Dec 2026.

### What comes next in chunk M

- Sources, mappings, coverage and explicit precedence, and the resolver that picks one source per site and window.
- One reusable metrics tool that takes a published metric id, and the classifier's glossary read from the published dictionary.

Nothing in chunk 411 changes what anyone sees: no tool, page or answer reads the dictionary yet.
