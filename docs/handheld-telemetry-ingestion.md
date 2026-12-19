# Handheld telemetry ingestion

Written 18 Dec 2026, chunks 361 to 365.
This describes a second kind of log beside the WMS server log, how it travels through the existing pipeline, and how it is switched on.
It holds no server addresses, folders or customer names: this repository is public.
The fetch rules that both kinds of log share, and how to add a machine, a kind or a route, are in [`ssh-log-fetch-rules-and-reuse.md`](ssh-log-fetch-rules-and-reuse.md).

## What it is

The handheld app writes its own log: one JSON object per line, one line per event.
An event is a network call (with its timings and outcome), an app start, a sign-in, a crash, an upload of the log itself, or a snapshot of a screen's settings.
Every line carries the same envelope (`ts, level, event, seq, session, device_number, device_name, user, warehouse, transaction, app_version`) and `attrs`, whose keys depend on the event.

It shows what the WMS server log cannot: calls that never reached the server, how long a call took as the handheld saw it, crashes, and which app version each handheld runs.

## How it travels

```
        WMS machine
 ┌───────────────────────────────┬─────────────────────────────────────┐
 │ WMS server log folder         │ telemetry folder                    │
 │   server log   .1 .2          │   telemetry log   .1 .2             │
 └───────────────┬───────────────┴──────────────────┬──────────────────┘
                 │ SSH                              │ SSH
 ┌───────────────┴───────────────┐ ┌────────────────┴──────────────────┐
 │ source row  wms-1             │ │ source row  wms-1-handhelds       │
 │ kind: WMS server log          │ │ kind: Handheld telemetry          │
 │                               │ │ can be added only when the switch │
 │                               │ │ is on; kind is fixed for the row  │
 └───────────────┬───────────────┘ └────────────────┬──────────────────┘
                 └─────────────────┬────────────────┘
                                   ▼
 ┌─────────────────────────────────────────────────────────────────────┐
 │ SSH FETCHER   one loop per data space, rows in name order   shared  │
 │ lock per machine · list · probe · checkpoint · download new bytes   │
 │ WMS rows: rules exactly as before                                   │
 │ telemetry rows only                                                 │
 │   · checkpoint stops at the last complete line                      │
 │   · a skipped or resumed part is proven by a content check,         │
 │     otherwise the file is read again from the start                 │
 │   · a record longer than the read window is dropped and logged      │
 │   · always through the queue, never parsed inline                   │
 │   · switch off: the row is skipped, not failed                      │
 │   · folder or file not there yet: the row waits, not failed         │
 └──────────────────────────────────┬──────────────────────────────────┘
                                    ▼
 ┌─────────────────────────────────────────────────────────────────────┐
 │ QUEUE  log_source_objects      shared · log_format on each range    │
 │ one limit of waiting ranges per data space, both kinds              │
 └──────────────────────────────────┬──────────────────────────────────┘
                                    ▼
 ┌─────────────────────────────────────────────────────────────────────┐
 │ PARSE WORKER  one loop · first in first out · claim · lease ·       │
 │               retry · dead letter                          shared   │
 │               ingestor_for(log_format)            the only switch   │
 └───────────────┬──────────────────────────────────┬──────────────────┘
                 ▼                                  ▼
 ┌───────────────────────────────┐ ┌───────────────────────────────────┐
 │ WMS server log reader         │ │ Handheld telemetry reader         │
 │ guard: a range whose first    │ │ one JSON line = one event         │
 │ line is a telemetry event     │ │ lock per data space               │
 │ is refused                    │ │ handheld_events                   │
 │ log_entries                   │ │ handheld_sessions                 │
 │   ▼ stitch worker             │ │ handheld_devices                  │
 │ log_transactions              │ │ source_rejected_lines             │
 │   ▼ analytics workers         │ │ warns when one source shows two   │
 │ facts · rollups · forecast    │ │ WMS servers                       │
 └───────────────────────────────┘ └────────────────┬──────────────────┘
                                                    ▼
                                   ┌───────────────────────────────────┐
                                   │ RETENTION  hourly tick            │
                                   │ counted from when we stored it    │
                                   │ small batches · data spaces in    │
                                   │ turns · same lock as the reader   │
                                   └───────────────────────────────────┘
```

The left lane is the WMS server log as it always was, with one addition: the guard.
The right lane is new.
Everything between the source rows and the two readers is one shared path.

- A data space (`customer_code`) comes from the source row a file was fetched through, never from the handheld.
- A handheld is not tied to a company or a site; `warehouse` is a value of each event, as the line states it.
- `company` is stored empty; it is to be filled from the WMS's own record of the same call (`req_id` equals `log_transactions.reqid`).

## Rules that differ from the WMS log

The fetcher treats a telemetry source differently in these ways, and a WMS source in none (`app/services/source_ingestion/log_formats.py`, `remote_fetcher.py`).

- Complete lines only.
  The checkpoint of the active file stops at the last newline, so a line the server is still writing is read whole by a later poll.
  A rotated copy (`name.1`) is read to its end.
- Queue only.
  With the parse queue switched off the fetcher parses inline with the WMS parser, so a telemetry source is skipped before any connection.
- No byte is skipped unproven.
  The checkpoint stores a content check (crc32 + adler32) of every byte it has passed.
  Before reading from an old offset, or treating a file as an already-read one under a new name, the fetcher reads those bytes and compares; without proof the file is read from its start.
  This costs one extra read of the already-read part of a file whenever it has new bytes.
- A record longer than one read window is dropped whole and reported (`fetch.record_oversized`).

```
 poll 1  file ends with a complete line        checkpoint = end of file
 poll 2  file ends with half a line            checkpoint = the last newline
         (still being written)
 poll 3  the line is complete now              read whole, once
 rotated copy ends without a newline           read to its end: it will
                                               not grow again
 one record longer than the read window        dropped whole and logged,
                                               never split into pieces
```

A fifth difference is about a folder with nothing in it.

- A telemetry source waits.
  Not every machine has the telemetry folder, and one that will have it may not have it today.
  When the server answers and the folder is missing, or holds no matching file yet, the source is not a failing server: its status is "waiting" with the reason, its failure counter stays at zero, it is never switched off for this, and the first poll that finds a file starts fetching.
- The SSH library gives the same "No matches found" for a missing folder, an empty folder and a folder the account may not read.
  So the fetcher asks the server again (the folder itself, then its listing) and only true absence is a wait.
  A folder that cannot be read, a wrong password and a server that cannot be reached are failures as before.
- A machine with no telemetry source row is never asked about telemetry at all.
- A WMS source does not wait: nothing matched is a failure, as it always was.
  Only its wording changed: the error says "the folder ... does not exist" or "no file in ... matches ..." where it used to say "No matches found".
- The hint stays on the row (`waiting_reason`).
  A connection test stores it too, so a row with auto-poll off, which is never polled, shows the hint of its last test.
  It is cleared by a poll or test that finds a file, by a failure, and when the host, folder or pattern of the row is changed.
- A start point survives the wait.
  "From now" (and "from this time") can only be applied to files that exist.
  Chosen while the folder is missing, it is kept on the row (`pending_start_mode`) and the first fetch that finds a file runs as that start: with "from now" every file present at that moment is marked as read and only what is written afterwards is fetched.
  Everything the files hold at the first poll that can apply the start is skipped, however long that poll was delayed; this is not limited to one minute.
  A row that waits without such a choice reads the first file from its start.
- A start is owed until a fetch has applied it to every file it listed (`_start_still_owed` in `remote_fetcher.py`).
  A setup run that fails (a refused file, a server that cannot be reached), that waits, or that loses a file to a rotation between the listing and the read has not applied it, so the start stays on the row and the next fetch that can apply it does.
  Enabling a row after such a run therefore never reads from byte zero.
  When a start is applied again after a poll that lost a file, the files it had already marked are marked again at their new end, so lines added to them in between are skipped too.
  This holds for every kind of log, the WMS server log included; before, a failed "from now" followed by enabling the row read the whole history.
- "All existing history" replaces an owed start: the dialog sends `pending_start_mode: null` with the enable, and a "full" fetch drops it too.
  A plain enable is a resume and keeps it.
- A listed file that cannot be read fails the poll.
  Only a file that has vanished between the listing and the read (a rotation in progress) is passed over; a permission error on a file is reported and counts as a failure.
  This is one rule for every kind of log.
  For the WMS server log it changed one rare case: a file that could be listed but not opened always failed the poll, and a file whose size and time the server refused was passed over silently; now that fails too.
- "Waiting" is said only while the poller is looking: when the last attempt is older than three polling intervals the row reads "stale".
- The connection test is bounded end to end by `ssh_test_timeout_seconds` (30) and each of its steps by the SFTP operation timeout, so it always ends with a result or a timeout message.
- The dialog runs the connection test right after a server is added, so a mistyped folder shows on the new row at once.
  The server is saved either way.

"Start from now" (seed) stops at the last complete line and stores the content check, so it still holds after the file rotates.

## What is stored, and why a replay is harmless

- An event is one row per `(customer_code, session_id, seq)`.
  The app numbers the lines of one run of itself, so that triple is the event; reading a line again stores nothing.
- The identity fields are taken exactly as sent or the line is refused: nothing in `session`, `device_name` or `seq` is trimmed, cut or cleaned.
- One exception, found in real data: the app writes the first line of a start, the app start, before it knows the handheld's name, with `device_name` as the empty string.
  Such a line is stored with no handheld name; an absent, null or malformed name is still refused.
  A session takes its handheld from its latest line that names one, and a session with no such line is kept without a handheld and belongs to none.
- A line that claims a stored identity with other content is not stored and not counted; it is kept in `source_rejected_lines` and its session is flagged.
- `handheld_sessions` is recomputed from the events of a session, and `handheld_devices` from the sessions of a handheld.
  So a range read twice, or the parts of a file in another order, end in identical rows.
- A line the parser cannot read, or a record the database refuses, is kept in `source_rejected_lines` with its reason and its text (at most 8 KiB).
  An outage or a timeout is not a refusal: the range fails and the queue retries it.
- A session is marked `is_on_other_server` when it points at another WMS server than most sessions of its source.
  A line does not say "live" or "test": the data space is the folder's, and a folder can hold a few sessions of another environment (on the dev trial, 5 of 595, whose request ids were found in the other data space).
  The session is kept where it is; the mark lets a count leave it out.
  It is recomputed for the whole source whenever a session of it starts and after retention, so it does not depend on the order of arrival.
  A session that names no server is not marked.
- `device_at` is the handheld's own clock, which runs ahead by minutes on real devices; `server_at` is the WMS server's clock from the reply.

The layers that keep a file from being counted twice, or skipped, in the order they apply:

```
 same size, same time, same head            skip                 layer 1
 file grew                                  prove the part       layer 2
                                            already read by its
                                            content check, then
                                            read the new tail
 renamed to name.1, a new active file       name.1 is matched    layer 3
                                            by content check,
                                            not by its head only
 proof fails or is missing                  read from the start  layer 4
 crash before the commit                    nothing was marked   layer 5
 line (session, seq) read again             insert ignored       layer 6
 same (session, seq), different content     first stored wins,   layer 7
                                            the other is kept
                                            aside, not counted
```

Layer 1 is the one assumption left: a file at the same path with the same head, size and modification time is taken as unchanged without being read.

## What the two kinds share

The two kinds are separate in what they store and shared in how they get there.

- Separate: the tables, the reader, the retention and the lock.
  A telemetry line that cannot be read is kept aside; it never reaches a WMS table.
  A telemetry file fed to a WMS source by mistake is refused by the guard.
- Shared: the fetch loop of a data space (sources in name order), the limit of waiting ranges per data space, the one parse loop (first in, first out), and the database.
  A large telemetry backfill can therefore make WMS ranges wait: the fetcher reaches the WMS source later in a round, WMS fetching pauses while the queue is at its limit, and a WMS range queued behind many telemetry ranges is parsed after them.

So telemetry cannot change what the WMS log stores, but it can delay it.
How much is measured before a live source is enabled (see the checks below); limits per kind are added only if that measurement asks for them.

## Adding another log kind

```
 1. the kind and its fetch rules   log_formats.py: two yes/no traits
 2. its reader                     a class that meets contract.py,
                                   registered under its kind in ingestors.py
 3. its table(s)                   with an access rule and a retention
 4. a source row                   folder + pattern + kind, in the dialog
 untouched: fetch loop, queue, parse worker, retries, rotation
```

All three files are in `app/services/source_ingestion/`.
A kind nobody described in `log_formats.py` is fetched as the WMS log always was.

## Searching it

The searches that have an index today, all inside one data space:

- By date: a time range (`ix_handheld_events_customer_device_at`).
- By person and date: one person's events in a time range (`ix_handheld_events_customer_user`).
- By handheld and date (`ix_handheld_events_customer_device`).
- One session in line order (the unique key), and the handheld side of one WMS call (`ix_handheld_events_customer_req_id`).

The time in these searches is `device_at`, the handheld's own clock, which runs minutes ahead on real devices.
A search for one hour can therefore miss or include events at its edges.
A search by event type, failure, warehouse, app version or a value inside `attrs` has no index of its own: it reads the time range asked for and filters.
An index is added with the screen or question that needs it, because each one slows every insert.

## Switching it on

1. Set `HANDHELD_TELEMETRY_SOURCES_ENABLED=true` in the backend's environment and restart the backend units.
   With it off (the default) no source can be created with the kind, a source that already has the kind is not fetched, and `GET /api/v1/logs/ssh-sources/log-formats` offers only the WMS server log.
2. Create a second source row for the machine, with the kind "Handheld telemetry", the telemetry folder and its file pattern.
   The kind cannot be changed afterwards; a wrong row is deleted and created again.
3. Use "start from now" if the history is not wanted, then enable the row.

## Pausing it

- One source: turn its auto-poll off in the dialog.
  The poller no longer fetches from it; its checkpoint stays, so turning it on again continues where it stopped.
  This does not stop a manual fetch: "fetch now" pulls from every source that has auto-poll off, this one included.
  To make sure nothing is fetched from a source at all, delete its row (what it collected is kept), or switch the kind off as below.
- All of telemetry on a server: set `HANDHELD_TELEMETRY_SOURCES_ENABLED=false` and restart the backend units.
  Every telemetry source is then skipped on each poll, reported as a skip and not as a failing server, so no source is switched off by the failure counter.
  Ranges already in the queue are still parsed, because their checkpoints have moved past those bytes.
  What is stored stays, and retention goes on.
- To remove what was stored for a data space, the full wipe of its logs (`DELETE /api/v1/logs/data?confirm=true`) removes WMS data and telemetry alike.

A WMS source whose folder also holds the telemetry file is protected in the usual case: a WMS range whose first line is a telemetry event is abandoned before anything reaches `log_entries`.
The guard looks at the first line only, within the first 64 KiB of the range.
A range that begins with anything else, for example in the middle of a WMS entry, is not refused even if telemetry lines follow, so the guard is a safety net and not a reason to point a WMS source at a folder that holds both files.

## Retention and access

- Events are kept `handheld_events_retention_days` (60), counted from when the row was stored, and deleted in small batches on the hourly partition worker tick.
- The batches of one pass are shared between the data spaces in turns, one batch each, and the next pass starts after the data space served last.
  A data space with a large backlog therefore cannot keep the others from being pruned.
- A batch that fails is logged as `handheld.retention_batch_failed` with its data space and tried again on a later pass.
  The other data spaces and the refused lines are still pruned in that pass.
- The four tables are in the scoped data registry as "read only by a person who may see every site".
  A site rule comes with the first screen that reads them.

## Checks before a live source is enabled

The first run of these checks on a real server, and what was decided from it, is in [`ssh-log-fetch-rules-and-reuse.md`](ssh-log-fetch-rules-and-reuse.md), section 12.
In short: a backfill of old telemetry files delays WMS data by about a minute once per machine (accepted, with the fix written down), and a folder can hold a few sessions of another server (stored and marked).

- The WMS server log stores the same entries and transactions as before.
- WMS fetch-to-parse lag stays acceptable during a telemetry backfill (the parse queue and the backlog limit are shared).
- A half-written line, a rotation and a full re-read lose no event and change no count.
- Each telemetry source shows sessions of its expected WMS server only.
  This is checked per source, against the server that source is meant to read, with `storage.servers_by_source` or:

```sql
SELECT source_name, left(attrs->>'server', 512) AS server_url, count(DISTINCT session_id) AS sessions
FROM handheld_events
WHERE customer_code = :data_space AND event = 'session.app_start'
GROUP BY 1, 2;
```

  It reads the app start events only, through the index `ix_handheld_events_app_start_server`.
  A session whose app start line is not stored says no server and is not counted.
  The log line `handheld.server_mixed` is raised when a source shows a second server, looking at all its earlier ranges.
  Its absence proves nothing by itself: a file that holds only the wrong server's sessions raises no warning, which is why the query above is compared with the expected server.

## Not built yet

- Company on events, and a site access rule.
- Metrics, rollups and Ask tools over this data.
  The web app lists a day's events (chunk 369, see `web-company-and-site-choice.md`); nothing else reads these tables yet.
