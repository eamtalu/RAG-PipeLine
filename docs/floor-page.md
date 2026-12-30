# The Floor page's feed (chunk 426)

The Teams Floor page draws a site's building in 3D and answers questions on it.
This backend sends what happened there; the drawing itself lives with the edge.

## Turning it on

Set `TEAMS_FLOOR_SITES` to the sites whose floor the edge can draw, for example `acme:AAA,acme:BBB`, and restart the Teams consumer.
Empty is off, and nothing is read or written.

## What it writes

Five rows per site, under the enabled company's key only; the wire shape is in `app/services/teams/mirror_rows.py`.

- `site_floor`: what was known of each place before the night, item names, the last usual nights.
- `site_floor_tonight` and `site_floor_last_night`: every scan of the night.
- `site_floor_orders` and `site_floor_last_orders`: order lines, pick lists and the stock of each place over time.

A night runs from noon to noon at the site, and every time in a row is in seconds from its start.
Rows that did not change are not written again, so last night's rows are written about every half hour, only to keep them alive.

## How it reads

`app/teams_consumer.py` runs `floor_page.sweep_once` in a loop of its own.
Every read goes through `company_reader`, so it is limited to one company and the warehouses its site stands for; when those change, what was held is dropped.
`RollingWindow` keeps 33 days of scans and 8 days of WMS answers in memory and reads only the last 30 minutes again, the last 26 hours once an hour and everything every six hours, for lines that arrive late.

## When a pass starts (chunk 427)

A pass starts when the analytics store has folded new lines for a customer whose floor is drawn, not when a timer ends.
`app/services/teams/floor_pacing.py` asks one small question every two seconds: has the customer's analytics revision moved since the last pass began.
Three settings stand around it.

| Setting | Default | What it is |
| --- | --- | --- |
| `TEAMS_FLOOR_SECONDS` | 60 | The longest wait between two passes, so a quiet floor is still read once a minute. |
| `TEAMS_FLOOR_MIN_SECONDS` | 5 | The shortest gap between two passes while lines keep arriving. |
| `TEAMS_FLOOR_WATCH_SECONDS` | 2 | How often "anything new?" is asked. |

A revision that cannot be read counts as no news, so the longest wait still starts the pass.
The logs themselves are fetched over SSH every minute by default; a figure can never be newer than the last fetch.

## What a pass builds, and writes (chunk 427)

Measured before this chunk: a round came every 71 seconds, and each pass named a month of scans again and rebuilt all five rows.

- The facts and last night's orders are built from records before tonight began, so they are kept until such a record changes.
  `RollingWindow.changed_from` says from which moment a read changed the records, and a row older than that moment is left alone.
- A month of scans is named once; after that only the new scans are (`NameKeeper`).
- The two rows of scans are built every pass; they are small.
- Tonight's orders are the largest row that changes, over 100 KB, and a write is charged by its size.
  They are written at most every `TEAMS_FLOOR_ORDERS_SECONDS`, 60 by default; 0 writes them with every pass.
- A pass that fails after reading leaves a note of what changed, so the next pass still builds from it.

Each round that wrote a row leaves one line in the log with where its time went:
`teams.floor_round sites=1 rows=2 read_s=0.4 build_s=1.1 write_s=2.0 all_s=4.2`.

## The rules worth knowing

- **Stock** is the last balance the WMS showed, then every scan after it.
  A pick logged a few seconds after a balance is not in that balance yet; this was measured on a week of calls, not assumed.
- **A count** corrects a known stock by its difference, because it sees one batch.
  It stands for the stock only where nothing is known of the place.
- **A receipt in cases** with no known case size makes the stock unknown until the next balance.
- **An order line** is known only after somebody opened its pick list on a handheld.
- **A line on a second pick list** is what is still to pick, so it comes on top of what was picked, and the total is never less than the lines were first listed with.
- **A list opened within six hours before noon** and not done by then belongs to the night that picks it.
- **A delivery that was at risk** and leaves in the night is sent even when nobody scanned it yet.
- **A lorry that leaves exactly at noon** belongs to the night that ends then, because that night picked it.
