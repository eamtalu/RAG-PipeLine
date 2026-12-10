# Issue next steps (chunk 324)

Each kind of issue has its own "What to do next" list on the Issues page.
A list belongs to one company, and either one site or the whole company.

## Where a list comes from

- `issue_next_steps` holds one row per step, in order (`position` from 0).
- The ADVISORIES row carries every list of the company under `next_steps.kinds.<kind>`: `company` and `sites.<site_id>`.
- The edge picks the selected site's own list, then the company's list.
- A kind with no company list gets the default from `app/services/advisories/next_steps.py` (`DEFAULTS`), so the panel is never empty.
- The agent's own advice for one issue (`advisories.recommended`) stays above the list.

## The issue's own facts (chunk 325)

A step's words may name the issue's facts in curly brackets, and the page fills them in for each issue.
For example `Recount {item} at {location}` reads "Recount Peach at C02A" for one issue and "Recount Ginger at A-01-02" for another.
The fields are listed in `next_steps.FIELDS`: `item`, `code`, `location`, `counted`, `system`, `difference`, `releases`, `units_short`, `route` and `customer`.
A field an issue does not have is left out, together with the small word before it ("at", "for"), so a sentence never shows a bracket.
A list that names an unknown field is refused when it is written.
The first step of every list is its main one, and the page draws it highlighted.

## How a list is written

- Today: `scripts/seed_issue_next_steps.py <file.json>` replaces the lists the file names (see its docstring for the shape).
- Keep the file outside this repository, because it names a customer.
- Later: an Admin screen in Teams sends the same lists through an admin command that calls `next_steps.replace_list`, so the checks stay in one place.

## Actions

Every step names one action from `next_steps.ACTIONS`.
Today the page draws every step as a marked placeholder (owner's decision, 9 Dec 2026).

| Action | Today | How it would be connected |
| --- | --- | --- |
| `acknowledge` | exists | the page sends `advisory_act` with action `acknowledge` for the issue |
| `resolve` | exists | `advisory_act` with action `resolve`; needs `run_actions` and asks first |
| `ask_about_issue` | exists | open the Ask pane with `{advisory_id}`, so `explain_advisory` reads the issue first |
| `watch_location` | exists | the watchlist add command for the issue's `source.location` |
| `notify_team` | to build | post the issue to a notification group's channel through the announcer |
| `wms_recount_task` | to build | a WMS integration that creates a count task for the location |
| `wms_replenishment_task` | to build | a WMS integration that creates a replenishment for the pick face |
| `wms_stock_adjustment` | to build | a WMS integration that posts an adjustment once a recount confirms it |
| `check_reserve_stock` | to build | read the item's stock outside the pick face (a WMS stock read) |
| `view_affected_picks` | to build | open the item's short releases this week (pick_release rows by item) |
| `view_orders_at_risk` | to build | needs a stock on hand against order demand feed, which does not exist |
| `view_dispatch_blockers` | to build | list the route's unpicked lines and missing stock before cut-off |
| `view_eligible_orders` | to build | needs batch use-by dates and each order's minimum shelf life |
| `escalate_to_quality` | to build | post to the site's Quality group through the announcer |
| `trace_affected_orders` | to build | needs batch numbers on picks, to find the orders a batch went to |

To connect an action that exists: the panel turns its step into a button that does what the "exists" column says, and drops the placeholder mark.
To add a new action: add it to `ACTIONS` with `is_connected` false, then build its command, then set `is_connected` true.
A step whose action is not connected stays a placeholder, so a list can name an action before it is built.
