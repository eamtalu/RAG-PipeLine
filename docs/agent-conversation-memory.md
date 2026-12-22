# Conversation memory: focus subjects

Since chunks 380 and 381 the agent keeps, for each turn of an Ask conversation, a small record of what the turn was about.
It is called a focus subject.
It lets the intent classifier tell which earlier subject a follow-up such as "and yesterday?" refers to.

## What a subject is (`app/agent/context/subjects.py`)

A subject is built in code from what a run really did: the arguments of its successful data tool calls.
A model never writes one.

| field | meaning |
| --- | --- |
| `id` | the short id the classifier is offered, `s` plus the start of the request id |
| `site_id` | the site selected at that turn; `all` or empty means All sites |
| `asked_at` | when the turn was asked |
| `fields` | argument name to the value used: `tools`, then for example `route`, `day`, `where` |
| `sources` | per field, how it is known: `user_words`, `clarification_answer` or `tool_args` |
| `provenance` | the strongest source among the fields |

It holds no question text, no answer text and no figure.
Figures are always fetched again.

## A tool's choice is never the person's words

A successful tool call proves what was queried, not what the person meant.
So each field has its own source, and a field is `user_words` only when the question names that very thing.

- A code with letters, such as `BCHAM` or `H-07`, counts when it stands in the question as a whole word.
- A bare number counts only right after the word for its kind: "route 14", "item 100230", "delivery #25899", "request 5581590".
- When and how the data was cut (`day`, `where`, `group_by`) is never marked as the person's words: code cannot tell whose choice that was.
- A field with several values is the person's words only when every value was named.

Example: "Why did route 14 leave late on Thursday?" runs `at_risk_vans(route="14", day="2026-12-17")`.
The route is `user_words`; the day is `tool_args`.

Example: "Show me shorts for the last 14 days", and the model calls a tool with `route="14"`.
The person asked for 14 days and named no route, so the route stays `tool_args`.
Without this rule the next question, "what about yesterday?", could be answered for route 14, with correct figures for a filter nobody asked for.

Example: "what happened to item 100230 on Friday?" runs a search with the item, a user and a delivery number.
Only the item is `user_words`; the user and the delivery stay a tool's choice.

A subject chosen on a clarification card will get `clarification_answer` when that card exists (the run plan chunk).

Rules:

- Only successful calls that read data count. Calls that draw (the `presentation` namespace) or act (`actions`) are left out.
- The last three such calls describe the subject, the same number the history replays.
- An argument whose value was hashed in the trace (a sensitive one) never enters a subject.
- A run that read no data has no subject.

## The shortlist (`app/agent/context/shortlist.py`)

Before a question is classified, code picks at most four earlier subjects of the same conversation.
The order is: a subject the question itself names, then one the person stated in their own words, then the most recent.
Each becomes one line for the classifier, with the person's own words kept apart from a tool's choices, for example `s3fa1c2d4: site=BRI | the person named: route=14 | chosen by a tool: day=2026-12-17 | 12 min ago`.
"Named" uses the same strict rule as above, so "and for the last 14 days?" does not bring a route 14 subject forward.

Example: three subjects are saved and the person writes "back to route 14, was it late?". The route 14 subject is first although it is the oldest.

Example: the person writes "and yesterday?". Nothing is named, so the order is strong provenance first, then newest.

## Where it is stored (`agent_focus_subjects`)

The gateway saves the subject after the run, behind the `SubjectStore` port (`app/agent/gateway/memory.py`, `app/agent/gateway/ports.py`).
The Postgres adapter is `app/services/agent_subjects/store.py`.

- "All sites" is a view, not a list. Saving therefore notes the sites the run could really read, taken from its trusted data scope and never from a model's arguments: `["BRI"]` with Brighton selected, `["BRI", "LON"]` on All sites for someone holding both.
- Reading back rechecks today's access before a subject can reach a model. A subject is returned only to a scope that holds every site it covers: with a site selected, only subjects covering exactly that site; on All sites, only subjects whose sites are all still held.
  Example: on Monday a supervisor holding Brighton and London asks "which routes were late?" on All sites; the subject covers both. On Tuesday Brighton is taken away. The subject is not read back, because it may name a Brighton route. A subject asked with London selected is still read back.
- A site id alone does not say which warehouse it is. The subject is also bound to the data space and the one enabled company its run read in, and is read back only inside the same ones.
  Example: the enabled company changes from 701 to 702 while the site id `BRI` stays. A subject saved under 701 is not read back under 702, although the person still holds `BRI`.
  Example: a person in Test reads the test space; a subject saved there is not read back in Live, and the other way round.
- Whether the person named something is checked against their own message (`AgentRequest.asked_text`), never against the text after the channel added its scope note.
- The covered sites are the sites the run could read, which may be more than the sites its rows came from. That errs on the careful side: a subject is dropped rather than recalled when in doubt.
- A run with no data scope, or a closed one, saves nothing.
- Test mode writes to its own part of the memory (`AgentRequest.memory_partition`), so a test subject is never offered in Live.
- A request without a conversation id, which is every web request today, is neither saved nor loaded.
- A store that fails is logged (`agent.subject_save_failed`, `agent.subject_load_failed`) and never costs the person their answer.
- Rows are deleted with the history retention (`TEAMS_HISTORY_RETENTION_DAYS`), with a tenant purge and with a person's deletion.

## What uses it today

Only shadow mode. With `AGENT_CLASSIFIER_MODE=shadow` the earlier subjects are read and offered to the classifier, so the shadow period also measures which subject a follow-up refers to.
With the mode `off` subjects are still saved, and nothing reads them.
Answers are not changed by any of this: the answer model still gets the history it gets today.
`subject_note` (the selected subject as a data block for the answer model) exists and is used from the run plan onward.

## The clarification card (chunk 386)

When a follow-up fits two earlier subjects equally, the reply with the mode `on` is a card: "Which of these do you mean?" with one button per subject (`app/agent/gateway/choices.py`).

- **Asked once.** The typed reply to a card that is still unclear gets a plain request to say it in full, never a second card.
- **Saved.** The open choice is kept in `agent_pending_choices` behind the `ChoiceStore` port: the question to continue, what was already decided about it (kind of work, tool groups, a command's tool) and the subjects on the card. No answer and no figure. It expires after 30 minutes.
- **Used once.** A button sends the command `ask_focus` with the card's id and the subject's id. The Teams handler claims the card with one UPDATE that matches only an open, unexpired card, so a second press or a second device finds nothing.
- **Bound to the person and the view.** Only the person the card was shown to can claim it, in the same conversation, with the same site selected, in the same data space and company. A card from another view does nothing.
- **Closed by the next message.** Any new message in the conversation closes the open card, so an old button can no longer act.
- **Access rechecked on resume.** The person's right to ask is checked before the card is touched. The chosen subject is read again under today's access; if it can no longer be recalled the reply is "That choice is no longer available". The planned tools are cut by today's permissions as for any question.
- **No second classification.** The saved decision is reused with the chosen subject, whose fields now count as the person's own answer (`clarification_answer`). The answer fetches every figure again.
- **Never forged.** A run is "resumed" only through a claimed card (`resumed_choice()` in `app/teams_question_steps.py`); nothing a job says about itself can make it one.

Example: Sam has asked about route 14 and about item 100230 and writes "and yesterday?". He gets a card with two buttons, presses "route 14", and is answered for route 14 yesterday. Pressing the other button afterwards does nothing.
Example: Sam gets the card with Brighton selected, switches to London and presses a button. The card does nothing, and he is told to ask again.

The command kind `ask_focus` is listed in the `Command` model, which is mirrored in the Teams edge repository; the edge needs the same kind before a button can be sent.

## The mixed-topic follow-up, proven end to end (chunk 387)

`tests/test_agent_mixed_topic_acceptance_chunk387.py` is the acceptance test for carrying a subject.
Everything in it is real except the two models: the gateway, the run plan, the tool registry and its tools on planted data, and the Postgres subject store.

Sam, with Brighton selected, asks which items were short today, then whether a handheld request went through, then whether route 14 was late.
Then he writes "Back to the short releases. What about yesterday?".

- The classifier is offered the three earlier subjects as fields, and no earlier answer text.
- The answer model is sent the question and the one chosen subject: its filter (`where=shortfall<0`) and the site that was selected then (`site=BRI`).
- Nothing of the two unrelated turns is sent: not the request number, not the route, not either answer.
- Yesterday's figures come from a new tool call for 17 September, never from the earlier answer.

All six earlier messages (three questions, three answers) are handed to the gateway on turn 4, as the Teams channel does, and the test checks that neither model is sent any of them.
A second test is the control: with the mode `off` the same earlier messages are sent to the answer model, as today.
What the test does not prove is that a real classifier picks the right subject, because its classifier is scripted; that is measured by the release evals (`mixed-01` to `mixed-06` in `tests/evals/classifier.yaml`).

The carried subject says which site was selected at that turn, so the model knows what the subject was about; what may be read is still decided by the site selected now.
## What a clarification card's buttons say (chunks 395, 406)

The classifier chooses among earlier subjects from lines of fields, such as `site=BRI | the person named: route=14 | chosen by a tool: day=2026-12-17 | 12 min ago`.
A person is shown the same subject in words (`label_of` and `card_labels` in `app/agent/context/subject_labels.py`, chunk 406): "Route 14 - 17 Dec".
A subject with no named thing says what it measured, never its filters: "Short items, partly picked - yesterday", "Pick rate by user - last 7 days".
With no named thing and no known measure, the kind of data its tools read is used: "Vans at risk - yesterday".
A subject none of these can describe gets no label and is not offered on the card.
The site is added only when the card's subjects are from more than one site ("Route 14 at BRI"), and the age only when two labels would otherwise read the same ("Route 14, 30 min ago").
The card's buttons and the question in words use the same labels in the same order; the classifier's lines are unchanged.
