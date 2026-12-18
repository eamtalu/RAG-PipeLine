# Handheld telemetry ingestion

Written 18 Dec 2026, chunks 361 to 365.
This describes a second kind of log beside the WMS server log, how it travels through the existing pipeline, and how it is switched on.
It holds no server addresses, folders or customer names: this repository is public.

## What it is

The handheld app writes its own log: one JSON object per line, one line per event.
An event is a network call (with its timings and outcome), an app start, a sign-in, a crash, an upload of the log itself, or a snapshot of a screen's settings.
Every line carries the same envelope (`ts, level, event, seq, session, device_number, device_name, user, warehouse, transaction, app_version`) and `attrs`, whose keys depend on the event.

It shows what the WMS server log cannot: calls that never reached the server, how long a call took as the handheld saw it, crashes, and which app version each handheld runs.

## How it travels

```
 SSH source row, kind handheld_telemetry          (its own row, same machine as the WMS source)
        │  fetcher: lock per machine, checkpoints, rotation        shared with the WMS log
        ▼
 log_source_objects (queue), log_format copied onto each range    shared
        │  parse worker: claim, lease, retry, dead letter          shared
        ▼
 ingestor_for(log_format)                                         the one switch
   ├─ m3_dotnet           → log_entries → stitch → analytics      unchanged
   └─ handheld_telemetry  → handheld_events, handheld_sessions,
                            handheld_devices, source_rejected_lines
```

- A data space (`customer_code`) comes from the source row a file was fetched through, never from the handheld.
- A handheld is not tied to a company or a site; `warehouse` is a value of each event, as the line states it.
- `company` is stored empty; it is to be filled from the WMS's own record of the same call (`req_id` equals `log_transactions.reqid`).

## Rules that differ from the WMS log

The fetcher treats a telemetry source differently in four ways, and a WMS source in none (`app/services/source_ingestion/log_formats.py`, `remote_fetcher.py`).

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

"Start from now" (seed) stops at the last complete line and stores the content check, so it still holds after the file rotates.

## What is stored, and why a replay is harmless

- An event is one row per `(customer_code, session_id, seq)`.
  The app numbers the lines of one run of itself, so that triple is the event; reading a line again stores nothing.
- The identity fields are taken exactly as sent or the line is refused: nothing in `session`, `device_name` or `seq` is trimmed, cut or cleaned.
- A line that claims a stored identity with other content is not stored and not counted; it is kept in `source_rejected_lines` and its session is flagged.
- `handheld_sessions` is recomputed from the events of a session, and `handheld_devices` from the sessions of a handheld.
  So a range read twice, or the parts of a file in another order, end in identical rows.
- A line the parser cannot read, or a record the database refuses, is kept in `source_rejected_lines` with its reason and its text (at most 8 KiB).
  An outage or a timeout is not a refusal: the range fails and the queue retries it.
- `device_at` is the handheld's own clock, which runs ahead by minutes on real devices; `server_at` is the WMS server's clock from the reply.

## Switching it on

1. Set `HANDHELD_TELEMETRY_SOURCES_ENABLED=true` in the backend's environment and restart the backend units.
   With it off (the default) no source can be created with the kind, a source that already has the kind is not fetched, and `GET /api/v1/logs/ssh-sources/log-formats` offers only the WMS server log.
2. Create a second source row for the machine, with the kind "Handheld telemetry", the telemetry folder and its file pattern.
   The kind cannot be changed afterwards; a wrong row is deleted and created again.
3. Use "start from now" if the history is not wanted, then enable the row.

## Pausing it

- One source: turn its auto-poll off in the dialog.
  Nothing more is fetched from it; its checkpoint stays, so turning it on again continues where it stopped.
- All of telemetry on a server: set `HANDHELD_TELEMETRY_SOURCES_ENABLED=false` and restart the backend units.
  Every telemetry source is then skipped on each poll, reported as a skip and not as a failing server, so no source is switched off by the failure counter.
  Ranges already in the queue are still parsed, because their checkpoints have moved past those bytes.
  What is stored stays, and retention goes on.
- To remove what was stored for a data space, the full wipe of its logs (`DELETE /api/v1/logs/data?confirm=true`) removes WMS data and telemetry alike.

A WMS source whose folder also holds the telemetry file is protected: a WMS range whose first line is a telemetry event is abandoned before anything reaches `log_entries`.

## Retention and access

- Events are kept `handheld_events_retention_days` (60), counted from when the row was stored, and deleted in small batches on the hourly partition worker tick.
- The batches of one pass are shared between the data spaces in turns, one batch each, and the next pass starts after the data space served last.
  A data space with a large backlog therefore cannot keep the others from being pruned.
- A batch that fails is logged as `handheld.retention_batch_failed` with its data space and tried again on a later pass.
  The other data spaces and the refused lines are still pruned in that pass.
- The four tables are in the scoped data registry as "read only by a person who may see every site".
  A site rule comes with the first screen that reads them.

## Checks before a live source is enabled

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
- Metrics, rollups, Ask tools and pages over this data.
