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

`app/teams_consumer.py` runs `floor_page.sweep_once` each minute, in a loop of its own.
Every read goes through `company_reader`, so it is limited to one company and the warehouses its site stands for; when those change, what was held is dropped.
`RollingWindow` keeps 33 days of scans and 8 days of WMS answers in memory and reads only the last 30 minutes again, the last 26 hours once an hour and everything every six hours, for lines that arrive late.
Measured on the development server: about 18 seconds for the first pass after a restart, about 2 seconds for each one after it.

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
