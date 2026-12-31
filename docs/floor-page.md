# The Floor page's feed (chunks 426, 427 and 430)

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

## The nights before last night (chunk 430)

A person types a delivery number on the Floor and wants to see how it was picked, also when that was days ago.
So the Floor keeps tonight and the nights before it, as many as `TEAMS_FLOOR_EARLIER_NIGHTS` says: 10 by default, and 1 keeps last night only, as before this chunk.

Each night before last night is a pair of rows of its own, keyed by the day the night starts on.

- `site_floor_night` (`SITE#<site>#FLOORNIGHT#<day>`): the night's scans, people and deliveries as last night has them, with `known` (the places and the usual nights before it) and `items` (the names of the items it mentions).
- `site_floor_night_orders` (`SITE#<site>#FLOORORDERS#<day>`): its stock, order lines and pick lists, with `items`.
- `site_floor_deliveries` (`SITE#<site>#FLOORDELIVERIES`): every kept night, newest first, and every delivery the page lists in one of them, with its customer and its night.
  The night list and the search of the page read this one small row.

### Who builds what

Tonight's rows are written again every few seconds and must never wait for a night that is over.
So the nights before last night have a loop of their own, `app/services/teams/floor_nights.py`, run by `app/teams_consumer.py` beside the floor loop.
It looks every `TEAMS_FLOOR_NIGHTS_SECONDS` (60) whether a night has to be built, and reads nothing when none has.

- At the start it builds every kept night; that read is the long one, weeks of logs, and holds nothing else up.
- After each noon it builds the one night that was last night until then.
- Every six hours it builds all of them again from a fresh read, for a log that was loaded days late.
  A row that came out the same is not written.
- A night built while the data had not reached its end is built again once it has.

The fast pass (`floor_page.py`) builds the list, because tonight's deliveries are in it.
It takes a night before last night from what that loop keeps, and lists it only once it is kept.
After a restart the list therefore holds tonight and last night at once, and the other nights as soon as their first build is done.

### Rules

- A night is built from the 32 days of scans and the 7 days of WMS answers before its start, up to its end, and from nothing later.
  That is what last night's rows are built from at noon, so a night keeps its figures on the day it gets rows of its own, and every later build of it gives the same row.
  A case size or a person's name first read after the night does not reach back into it.
- Its deliveries are read when it is built.
- The five rows of tonight and last night are built exactly as before; they do not depend on how many nights are kept.
- A delivery is in the list by the page's own rule: somebody picked for it, tried to, or loaded a box of it in that night, or it was late.
  A number in the list therefore opens on the page.
- A delivery somebody picked for is in its night also when no delivery record knows it, which is so until a package is made for it.
  It has no customer, route or departure, only its scans.
  A load alone does not make one: a load names a box, and a box's label only suggests a delivery number.
- The rows of a finished night live two days on the edge and are written when they change and once a day.
  The list changes with every delivery somebody starts, so it is written at most every `TEAMS_FLOOR_ORDERS_SECONDS`.
- Too large for one row, a night gives up what is least needed to follow a delivery: the places picked least before it, then the usual nights, then the item names.
  Its scans are cut only by the rule that cuts last night's.
- Test data gets the same nights: `test_mode/pages.sweep_floor_nights` keeps them for every test company somebody is in Test on.

Each look that built something leaves one line in the log: `teams.floor_nights customer=acme site=AAA built=9 rows=18 all_s=41.0`.

Example: on a Wednesday evening the kept nights are tonight, last night and the nine nights before, back to the Sunday of the week before.
A delivery picked on Monday morning is in the list under the night that started on Sunday noon; the page reads that night's two rows and draws its walk.
A number nobody picked or loaded in those nights is in no night of the list.

## The order of one second (chunk 430)

Two builds from the same records used to differ in the order of some lines and in a few stock figures, because records of one second came in the order the database happened to return them.
Scans are now read in the order of their moment, then the start of their call; WMS answers in the order of the log: moment, file, line.

## A count of several batches (chunk 430)

A count sends one record for each batch of an item at a place, within a second.
Where the stock of the place was not known, the first record used to stand for all of it and the others were taken as corrections of nothing, so the stock was one batch, and which one depended on the order of the two records.
The batches counted together now stand together for that stock.

Example, measured on live calls: a balance of 20, a pick of 2, then a count of 6 and 12, which is the 18 that were there.
A place counted as 10 and 2 with no balance in the days before used to show 10 or 2; it shows 12.
Where the stock is known, each batch still corrects it by its own difference.

## The rules worth knowing

- **Stock** is the last balance the WMS showed, then every scan after it.
  A pick logged a few seconds after a balance is not in that balance yet; this was measured on a week of calls, not assumed.
- **A count** corrects a known stock by its difference, because each of its records sees one batch.
  Where nothing is known of the place, the batches counted together stand for the stock (chunk 430).
- **A receipt in cases** with no known case size makes the stock unknown until the next balance.
- **An order line** is known only after somebody opened its pick list on a handheld.
- **A line on a second pick list** is what is still to pick, so it comes on top of what was picked, and the total is never less than the lines were first listed with.
- **A list opened within six hours before noon** and not done by then belongs to the night that picks it.
- **A delivery that was at risk** and leaves in the night is sent even when nobody scanned it yet.
- **A lorry that leaves exactly at noon** belongs to the night that ends then, because that night picked it.

## Whether the floor is being kept up to date (chunk 431)

The page shows when the newest scan was.
When that is hours old, a person cannot tell a quiet floor from a feed that has stopped.
So each site with a floor has one more small row, the pulse.

- `site_floor_pulse` (`SITE#<site>#FLOORPULSE`): `built_at`, `log_sources`, `log_read_at` and `log_read_every`.
- `built_at` is when this backend last worked the site's floor out.
  It moves with every pass, also one that found nothing new, so the row is written even on a quiet floor.
- `log_read_at` is the moment since which every source of the warehouse log that is switched on has answered.
  The slowest source decides: a floor is only known as far as its last source was read.
  It is null while one source never answered, or none is switched on.
- `log_read_every` is the longest wait, in seconds, between two readings of such a source, so the page can judge how old a reading may be.
- A source its breaker switched off after a row of failures still counts; one switched off by hand does not.
  Example: a server stops answering at 15:20 and the breaker switches its source off at 15:25; `log_read_at` stays 15:20, and the page can say so.

### Who writes it, and how often

`app/services/teams/floor_page.py` writes it at the end of each site's pass (`write_pulse`), with the sources read once per customer (`log_sources_of`).
A pass runs when new lines were folded, and at least every `TEAMS_FLOOR_SECONDS` (60) on a quiet floor.
The row is written at most every `TEAMS_FLOOR_PULSE_SECONDS` (30).
It is not counted in the `teams.floor_round` line, so a round that wrote nothing else stays out of the journal.
A site whose floor could not be worked out gets no pulse for that pass, so `built_at` grows old and the page can say that too.

The rule of the row is in `app/services/floor/pulse.py`; the contract revision is 3.68.
