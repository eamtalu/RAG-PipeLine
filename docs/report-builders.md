# Report builders (Gate 2 chunk I)

A report builder is backend code that works out one set of figures for a window, with fixed rules, and returns them with the window and the evidence behind them.
Pages read it, and from chunk J the agents read it through a tool, so a page, a Teams answer and the weekly review can never show two numbers under one name.
A model never computes a figure.

Code: `app/services/report_builders/`.

## Fill rate and lines fulfilled in full (chunk 410)

`app/services/report_builders/fill_rate.py`, from the `pick_release` settlement.

| Figure | Rule |
| --- | --- |
| Fill rate | (units expected - units short) / units expected; units short are summed over short lines only |
| Pick lines fulfilled in full | pick lines picked in full / pick lines that can be judged; a line picked over its order counts as in full, a partial pick does not |

The owner chose these rules on 22 Dec 2026.

- Example: Brighton orders 10 milk and 10 bread and picks 12 milk and 8 bread.
  The fill rate is 90%, because the extra milk does not replace the missing bread, and 1 of the 2 lines was fulfilled in full, 50%.
- Example: a window in which nothing was ordered has no figures (shown as a dash), never 100%.

Neither figure proves stock was missing: a line can be short for another reason, so the report says what happened, not why.

Both figures are over the pick lines the handhelds confirmed (`ConfirmPickLine`, one settled row per pick line), not every order line: a line nobody confirmed is not in the data, so the page says "pick lines" (review, 22 Dec 2026).
A line whose expected quantity never arrived is unknown: it is left out of both figures, counted in `lines_unknown`, and makes the report incomplete (`is_complete` false), so a missing quantity can never read as fulfilled in full.
The short, in-full and unknown counts come from one read grouped by the settlement's `is_short` flag, so they come from one snapshot and always add up.
Settlement rules are editable, so before reading, every input of the calculation is checked against the approved definition: the source method and key (`ConfirmPickLine`, one row per `ReportingNumber`), and every part of the rules for `expected`, `picked` (successful calls only), `shortfall` and `is_short`.
An edit refuses the report and the Stock page shows no band, rather than a figure built on, say, "shortfall < -5", or a `picked` that also sums refused calls, either of which turns an 8-of-10 pick into 100%.
The check and the read run in one read-only REPEATABLE READ snapshot, so an edit that rewrites the rules and rebuilds the rows during the report can never be half seen.
On 22 Dec 2026 both tmp-live and tmp-test on dev passed the full check.
The rates are returned unrounded (one unit short in 25,000 is 0.99996), and the page keeps "100%" for exact fulfilment.

The evidence returned with the figures: the window, the site, the source settlement, pick lines, lines fulfilled in full, unknown lines, units expected on the judged lines, units short, and units picked over the order (shown, never netted).

Where it is read:

- The Stock page row carries it for today and the last 7 days (`windows.today.fill`, `windows.week.fill`); `None` where the data space has no pick settlement.
- Not yet: Home, the executive Home, Releases, the all-sites view, the site checks and the watches still use their own calculation.
  The executive Home, the all-sites view and the site checks net over-picks against shorts (95.6% against 95.5% on dev for the week to 22 Dec 2026).
  They move to this builder in a separate pull request, with tests for any alert that changes, before the customer rollout.
