# The delivery finder (chunk 428)

The Teams Deliveries page has a field "Find a delivery by number".
A person types a delivery number and sees that one delivery in full: its lines, its packages, its photos and the steps the logs can prove.
This file describes the backend side; the screen is edge step 186.

## How a look-up travels

1. The page sends the command `delivery_find` with `{site_id, delivery, days}` (contract 3.65).
2. `app/services/teams/commands.py` routes it to `app/services/teams/delivery_lookup.py`.
3. The look-up checks that the sender may see the site, reads the delivery's settled facts inside the enabled company, and builds its row with `app/services/teams/delivery_one.py`.
4. It writes the row under the job that asked, as the row type `delivery_found` (key `JOB#<job id>#DELIVERY`, kept for one hour).
5. The edge reads that row for the overlay once the job is answered.

A number nobody picked in the period is also written, as `{found: false}`, so the page can say "no delivery 99999 in the past 10 days" from the same row.

## Rules

- The period is 10 days unless 30 or 90 is asked for; any other value is 10.
- A delivery number is digits only, at most 12; anything else is refused before a read.
- Whoever holds `view_own_site` at the site may look there; "all" needs `view_all_sites`.
- Two warehouses reuse delivery numbers.
  Looked up for "all", the site that picked the number last is shown and the others are named in `other_sites`.
- The look-up changes nothing, so it writes no audit line.
- It is refused on test data, like every delivery command.

## What the row holds, and where each part comes from

- Lines: `ConfirmPickLine`, the accepted picks only. A try without quantity is counted in `steps.picked.attempts`.
- Loaded, missing, waiting and the state of the delivery: the rules of `delivery_stats.py`, the same the page's list uses, so the two can never disagree.
- Packages: `NewDeliveryPackage` (made), the picks (filled), `LoadDeliveryPackage` (loaded) and `RecordPackingPhoto` (photographed).
- Customer, route and departure day: the package labels; an accepted label wins over a refused one and the latest over an earlier one.
- Photos: `RecordPackingPhoto`, with the file name, the package, who took it and when.
  The WMS answers each photo with the place it kept it; `store` says whether that is a cloud file share, a folder of its own disk or another web address, and `link` is given only for a web address.
- Steps: picked, packed and loaded, each with its first and last moment.
  Released, left and what happened at the door are not in the row, because the logs hold no fact for them.

Example: a delivery of two lines in two packages, where only the first package was load-scanned and the second was filled 30 hours ago.
The row says state `mismatch`, line 1 loaded, line 2 missing, package 1 `loaded` with its dock and package 2 `missing` with one photo.

## Limits

- At most 6,000 facts are read for one delivery; `incomplete` is true when the read was cut.
- A row keeps 300 lines, 300 packages and 150 photos, and says in `lines_more`, `packages_more` and `photos_more` how many it left out.

## Speed

Measured on realistic data on 30 Dec 2026, with no new index: 68 ms for 10 days (58,000 facts in the period) and 450 ms for 90 days (639,000 facts).
The read runs in the Teams consumer, behind the queue, so no web request waits for it.
If look-ups become frequent, the matching index is `(customer_code, delivery_number, event_time)` on `analytics_facts`.

## The pictures (chunk 429)

The button "Get images" of the overlay sends the command `delivery_pictures` with `{site_id, delivery, days}` (contract 3.66).

1. `app/services/teams/delivery_pictures.py` reads the delivery's photo records with the same checks and the same scope as the look-up.
2. For each photo kept in a cloud file share whose account this customer has connected, `app/services/teams/photo_store.py` signs a link that opens that one file, for reading only, over https, for ten minutes, and reads the picture with it.
3. Each picture is written under the job in parts a row can hold (`delivery_picture`, job id `<job>.<n>.<part>`), then the list of what was fetched (`delivery_pictures`).
4. The edge puts the parts together and serves the picture to the person who may see the delivery's site.

Rules:

- A photo store is connected per customer by sealing the storage account's key in `tenant_secrets`: `scripts/photo_store_key.py <customer_code> <account>`, with the key on standard input.
  The key is never an argument, never logged, and never leaves the backend; only signed links are used, and they are not stored either.
- Without a connected store the command is refused, and a look-up says so in `capabilities.pictures`, so the page offers no button it cannot honour.
- At most 60 pictures are fetched for one request, four at a time, each at most 2 MB and 20 seconds; `more` counts what was left out.
- A picture that cannot be read is named in `failed` with the reason, and the others still arrive.
- A photo the WMS kept in a folder of its own server is listed in `failed` as not kept in a connected store; reading such folders is not built.
- No SSH is involved, so the log fetch is not touched. The read runs in the Teams consumer, behind the queue.
- Nothing is kept: the rows expire within the hour.

Why the backend reads the pictures instead of handing the browser a link: the store accepts requests from the networks its owner allows, and a person's laptop or phone is usually not one of them.

Example: delivery 35130 has three photos in the connected share and one in a local folder.
The answer is "3 pictures of delivery 35130 fetched, 1 could not be"; the list names the three with their size and parts, and the fourth under `failed`.
