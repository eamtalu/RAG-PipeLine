# Fetching logs over SSH: the rules, what the two kinds share, and how to extend it

Written 18 Dec 2026, after chunks 361 to 365.
This is the one place that describes how logs are pulled from a remote machine as the code stands today: the rules, the error handling, the rotation handling, what the WMS server log and the handheld telemetry log share, and what to do when a new machine, a new kind of log or a new route arrives.
It holds no server addresses, folders or customer names: this repository is public.

Related documents:

- [`handheld-telemetry-ingestion.md`](handheld-telemetry-ingestion.md) - the telemetry kind in detail, and how to switch it on.
- [`ssh-log-fetch-hardening-and-per-customer-poller.md`](ssh-log-fetch-hardening-and-per-customer-poller.md) - why the poller is built as it is (Aug 2026).
- [`ssh-rename-cascade-reread-fix.md`](ssh-rename-cascade-reread-fix.md) - the rotation incident behind the head hash.
- [`frontend-ssh-integration-spec.md`](frontend-ssh-integration-spec.md) - the API the dialog uses.
- [`deletion-and-cleanup-semantics.md`](deletion-and-cleanup-semantics.md) - what each delete removes.

## 1. What was done on 18 Dec 2026

Before that day the fetcher knew one kind of log, the WMS server log.
The work added a second kind and made the fetcher ask "what does this kind need" instead of assuming.

| Area | What changed |
| --- | --- |
| Kind of log | Every source row and every queued range carries `log_format`. It is fixed when the row is created. |
| Rules per kind | `app/services/source_ingestion/log_formats.py` holds three yes/no traits per kind. The fetcher asks the trait; it does not name a kind. |
| Reader per kind | The parse worker picks a reader with `ingestor_for(log_format)` (`ingestors.py`). The WMS reader is the old code, moved as it was. |
| Whole lines | For a kind that asks for it, the checkpoint of the active file stops at the last complete line. |
| Proof before skipping | For that kind, bytes are skipped or resumed only when a content check proves they were read. |
| Oversized record | A record longer than one read window is dropped whole and logged, never split. |
| Waiting | A kind that asks for it waits when its folder or file is not there yet, without counting as a failure. |
| Start point | A chosen start ("from now", "from this time") is kept on the row until a fetch has applied it. For every kind. |
| Refused file | A file that is listed and then refused fails the poll. For every kind. |
| Clear errors | "No matches found" became "the folder ... does not exist" or "no file in ... matches ...". For every kind. |
| Connection test | Bounded end to end, stores what it found on the row, and the dialog runs it after every save. |
| Status | A new status `waiting`, which ages into `stale` when the poller stops looking. |

Three of these changed the WMS server log's behaviour, all on a poll that already had a problem: the refused file, the clearer error text, and the kept start point.
A healthy WMS poll makes the same calls to the server as before and stores the same rows; this was checked with a real log file against the code from before the work.

## 2. The path of a log line

```
 remote machine                    one folder per kind of log
        │  SSH (SFTP)
        ▼
 source row                        log_ssh_sources: host, folder, pattern, kind
        │
        ▼
 POLLER                            one loop per data space, its rows in name order
        │  per row: lock the machine, list, plan each file, download new bytes
        ▼
 QUEUE                             log_source_objects: one row per downloaded range
        │  written in the same transaction as the file's checkpoint
        ▼
 PARSE WORKER                      one loop, first in first out, lease, retry
        │  ingestor_for(log_format)
        ├─ WMS server log        → log_entries → stitch → log_transactions → analytics
        └─ handheld telemetry    → handheld_events, handheld_sessions, handheld_devices
```

Files that matter:

| File | What it holds |
| --- | --- |
| `app/services/workers/ssh_log_fetcher.py` | The supervisor: one poll loop per data space. |
| `app/services/mnp_log_ingestion/remote/ssh_client.py` | The connection: connect, host key, timeouts, the connection test, "why is nothing there". |
| `app/services/mnp_log_ingestion/remote/remote_fetcher.py` | Everything else about fetching: lock, listing, read plan, checkpoints, the queue row, the row's bookkeeping. |
| `app/services/source_ingestion/log_formats.py` | The fetch rules of each kind. |
| `app/services/source_ingestion/ingestors.py`, `contract.py` | The readers, and what a reader must offer. |
| `app/services/workers/log_parse_worker.py` | The queue consumer. |
| `app/api/v1/log_sources.py` | The API of the dialog, and the status rule. |

## 3. The connection

- One connection per machine at a time.
  A Postgres advisory lock keyed by host and port (`SSH_FETCH_LOCK_CLASSID`) is taken before connecting.
  The poller skips a machine that is busy and takes it on the next tick; an on-demand fetch waits up to `ssh_fetch_lock_wait_seconds` (30).
- The host key is pinned on the first successful connect and compared on every later one.
  A changed key refuses the connection (`SshHostKeyMismatch`).
  Changing host, port or user on a row clears the pin.
- Keys are given as a path on the backend host or pasted inline; an inline key is stored encrypted and never returned by the API.
- Every step has a time limit.
  Connect: `ssh_connect_timeout_seconds` (20).
  Each SFTP call: `ssh_operation_timeout_seconds` (60), through `ssh_client.op`.
  A timed-out call abandons the whole connection, because a cancelled SFTP channel is not safe to reuse.
  The connection test as a whole: `ssh_test_timeout_seconds` (30).
- Keepalive probes (`ssh_keepalive_interval_seconds`, `ssh_keepalive_count_max`) drop a connection that went silent.
- No database session is held across the network: every database touch uses its own short session.

## 4. The poll, step by step

For each enabled row of a data space, in name order:

1. Skip the row if its kind is switched off, or if the queue for the data space holds more than `log_parse_queue_max_pending` (500) waiting ranges.
2. Take the lock of the machine.
3. Connect and list the folder with the row's pattern.
4. For each listed file: open it once and take size, time and a hash of its first `ssh_fingerprint_bytes` (4096) from that one handle.
5. Decide what to read (the plan, section 5).
6. Download the new bytes in windows of at most `ssh_max_file_size`, cut at a line end.
7. Write the downloaded range to local storage, then write the queue row and the file's checkpoint in one transaction.
8. Stamp the row: success, waiting or failure (section 7).

A crash between steps 6 and 7 leaves no checkpoint, so the next poll reads the same bytes again.
A crash after step 7 is harmless: the range is in the queue and the checkpoint has moved.

## 5. Rotation and "what do I read from this file"

The remote machine rotates by renaming: `name` becomes `name.1`, `name.1` becomes `name.2`, and a new `name` starts.
A checkpoint is kept per path: size, time, how far we read, the head hash, and for some kinds a content check.

| What the fetcher sees | What it does | Plan name |
| --- | --- | --- |
| Same size and time as the checkpoint | Nothing. | `unchanged` |
| Same file, it grew | Reads from the stored offset. | tail |
| Same file, nothing new past the offset | Nothing. | `no-new-bytes` |
| The path now holds content we know from another path (head, size and time match) | WMS: skips it. A kind that needs proof: opens it and proves it first. | `rotated-content-skip`, `rotated-content-verify` |
| The path holds other content than before | Reads it from the start. | `rotated-reread` |
| A small file was replaced by another small file | Reads it from the start. Only for a kind that needs proof. | `replaced-small-file` |
| A listed file is gone when it is opened | Skips it for this poll; the poll still succeeds. | vanished |

Things to know:

- The head hash identifies content only once a file is at least 4096 bytes; below that the fetcher falls back to size and time.
- Checkpoints of paths that no longer exist are pruned after `ssh_checkpoint_retention_days` (30).
- Reading the same bytes twice is always safe, because stored rows have a unique key (section 8).
  So when in doubt the fetcher reads again; it never skips on a guess for a kind that asks for proof.

## 6. The rules that depend on the kind

`log_formats.py` holds one `LogFormatTraits` per kind.
A kind nobody described gets the default, which is the WMS server log's behaviour.

| Trait | WMS server log | Handheld telemetry | What it switches |
| --- | --- | --- | --- |
| `checkpoints_complete_lines` | no | yes | The checkpoint of the active file stops at the last newline. Resume and skip need a content check. A record longer than the window is dropped. "From now" stops at the last complete line. |
| `is_queue_only` | no | yes | The row is not fetched at all while the parse queue is switched off, because the inline path parses with the WMS parser. |
| `waits_for_its_files` | no | yes | A missing folder or no matching file is `waiting`, not a failure. |

One more per-kind fact is not a trait: `is_switched_on(log_format)`.
The WMS server log is always on; telemetry follows `handheld_telemetry_sources_enabled`.

Why the WMS log does not take the first trait: its parser folds a line without a timestamp into the entry above, so a cut line is repaired by the next range, and its long-standing behaviour was kept unchanged in this rollout.

## 7. Outcomes and error handling

A poll of one row ends in exactly one of four ways.

| Outcome | When | What is stored on the row | Counts as a failure |
| --- | --- | --- | --- |
| Success | Files were listed and handled. | `last_ok_at`, `last_attempt_at`; error and hint cleared; failure counter 0. | no |
| Skipped | Kind switched off; queue over its limit; machine busy. | Nothing. Reported in the run only. | no |
| Waiting | A kind that waits, and the folder or file is truly not there. | `last_attempt_at`, `waiting_reason`; failure counter 0. | no |
| Failure | Anything else. | `last_attempt_at`, `last_error`; failure counter +1. | yes |

Rules behind the table:

- One failing row never stops the others: each row is handled inside its own try.
- A row is switched off after `ssh_auto_disable_after_failures` (10) failed polls in a row (`auto_disabled_at`).
  Turning it on again clears the counter.
  Only the poller counts; an on-demand fetch does not.
- "Nothing matched" is never taken as absence by itself.
  The SSH library gives the same answer for a missing folder, an empty folder and a folder it may not read.
  So the fetcher asks again: does the folder exist, can it be listed, does it list a matching name (`reason_nothing_is_there_yet`).
  Missing or empty is a wait for a kind that waits and a clearly worded failure for any other; not readable is always a failure.
- A file that is listed and then refused fails the poll, for every kind.
  Only "no such file" is a skip, because that is a rotation in progress.
- A start point is owed until it is applied (`_start_still_owed`).
  A "from now" or "from this time" fetch that failed, waited, or lost a file to a rotation leaves the start on the row (`pending_start_mode`, `pending_start_from`), and the next fetch that can apply it does.
  "All existing history" and a "full" fetch drop it; a plain enable keeps it.
- The parse side has its own handling.
  A range is claimed with a lease (`log_parse_lease_seconds`, 120), retried with a growing delay (30 seconds to 30 minutes) up to `log_parse_max_attempts` (3), and then left as failed.
  A range that can never be parsed (unknown kind, wrong kind for its source) is abandoned at once.
  For telemetry, one unreadable line is stored aside and the rest of the range is stored; an outage or a timeout fails the range so the queue retries it.

Statuses the dialog shows, in the order they are decided: `disabled` or `auto_disabled`, `pending` (never polled), `degraded` (last poll failed), `waiting`, `live` (a recent success), `stale` (nothing recent).
`waiting` needs a recent attempt and `live` a recent success, each within three polling intervals; otherwise the row reads `stale`.

## 8. Why nothing is counted twice

| Layer | WMS server log | Handheld telemetry |
| --- | --- | --- |
| Checkpoint per path | yes | yes |
| Content known under a new name | head, size and time | head, size and time, then a content check of every byte passed |
| Queue row and checkpoint in one transaction | yes | yes |
| Unique key of a stored row | `(customer_code, entry_hash, timestamp)` | `(customer_code, session_id, seq)` |
| Summaries | Stitching is idempotent by a deterministic transaction id. | Sessions and devices are recomputed from the events. |

## 9. What the two kinds share, and what is separate

Shared, by decision ("keep exactly as today"):

- The poll loop of a data space, rows in name order.
- The lock per machine, so a WMS row and a telemetry row of the same machine take turns.
- The limit of 500 waiting ranges per data space.
- The one parse loop, first in first out.
- The database and the local disk.

Separate:

- The source row, with its own folder, pattern, checkpoints, failure counter and status.
- The reader and the tables.
- Retention: WMS data by daily partitions, telemetry by hourly batched deletes.
- The lock that serialises telemetry ingestion and telemetry retention per data space.

The consequence: a telemetry row cannot change what the WMS log stores, but it can delay it.
A long telemetry fetch delays the WMS row in that round, a telemetry backlog can pause WMS fetching at the queue limit, and a WMS range waits behind telemetry ranges queued before it.
This must be measured on a real server before a live telemetry source is enabled.

## 10. Extending it

### 10.1 Another machine or another customer with the same kinds of log

No code.

1. Create the data space if it is a new customer.
2. Add a source row per machine and per kind in the dialog: host, user, key, folder, pattern, kind.
3. The dialog tests the row at once; read the hint.
4. Choose where polling starts: from now, from a time, or all history.

Check before going live:

- The service account can list the folder and open the files.
- The file pattern matches only log files; any matching file that cannot be read fails the row.
- The machine's rotation scheme is rename with a numeric suffix (`name.1`).
  Another scheme (a date in the name, compression) needs the rotation rules looked at first.
- How many rows the data space will have, because they are polled one after another.

### 10.2 Another kind of log on a machine we already read

Three small pieces of code, none in the fetcher.

1. `log_formats.py`: add the kind and its traits.
   Ask three questions.
   Can a record be cut in two and still be read? If not, `checkpoints_complete_lines`.
   Does it need its own reader? Then `is_queue_only`.
   May the folder be absent on some machines? Then `waits_for_its_files`.
2. A reader class that meets `contract.py`, registered in `ingestors.py` with a label.
3. Its tables, with a migration, an entry in the ER diagram, an access rule, a retention, and a delete in `logspace_cleanup.py`.

Then decide, in writing:

- The unique key of a stored row. Without one, reading twice counts twice.
- What happens to a line that cannot be read: store it aside (`source_rejected_lines`) or fail the range.
- Which clock the rows are ordered by, and whether it can be trusted.
- Whether the kind needs its own switch like telemetry has.

### 10.3 The same logs by another route

Not possible without editing the fetcher today.
`remote_fetcher.py` calls the SSH library's client directly (`glob`, `stat`, `open`, `read`, `close`) and catches its error types.
The rules in sections 5 to 7 do not depend on SSH, but they are not separated from it.

What a second route would need first:

- A small interface for "a place files are read from": list, describe, open, read, close.
- The SSH client as its first implementation, translating the library's errors into three of our own: not there, refused, unreachable.
- The fetch file split by job, so the read plan and the checkpoints can be used without the transport.

The stand-in server used by the tests already has that shape, so this is a move of code, not a redesign.
It was deliberately not done in this rollout; see section 12.

## 11. Managing, scaling and resilience: what to consider

Known limits of the design as it stands, each with the sign that it has been reached.

| Limit | Why | Sign | What to do |
| --- | --- | --- | --- |
| Rows of one data space are polled one after another | One loop per data space | The time between two polls of a row grows past its interval | Poll rows of different machines in parallel; keep one connection per machine. |
| One parse loop for everything | Kept simple on purpose | Waiting ranges stay high; the fetcher reports "backlog exceeds" | Several parse workers (the claim is already safe for it), or a claim priority per kind. |
| One queue limit per data space, for all kinds | Kept as it was | A backfill of one kind pauses the other | A limit per kind. |
| Polls are fixed-interval | Simple | A failing server is asked every interval until it is switched off | A growing delay per failing row before the switch-off. |
| A row is switched off after 10 failures and stays off | No retry storm, no surprise backfill | A row found off days later | An alert when a row is switched off; today it is only visible in the dialog. |
| A refused file fails the whole row | Nothing may be hidden | One stray file stops a row | Keep patterns narrow; consider "read the rest and warn" if this bites. |
| Status is visible only in the dialog and the logs | No metrics yet | Problems are found by looking | Export per row: last success age, failure count, bytes fetched, queue age. |
| The poller, the parser and the web tier share one database | One Postgres | Slow inserts slow everything | Watch insert time during backfills; batch sizes are settings. |
| Telemetry time is the device's clock | The line has no other | Time ranges are off by minutes | Use the server's clock from the reply where there is one. |
| The fetcher has no transport interface | Section 10.3 | A new route needs fetcher edits | The restructuring in section 12. |

Practices to keep when changing this code:

- A new rule goes in as a trait of a kind, never as `if kind == ...` in the fetcher.
- A new way a poll can end must be one of the four outcomes, and must say whether it counts as a failure.
- Never skip bytes on a guess. Either prove it or read again and let the unique key drop the duplicate.
- Checkpoint and queue row stay in one transaction.
- Every call to a remote machine goes through `ssh_client.op`, so it has a time limit.
- No database session is held across a network call.
- A change to fetching is checked against a real WMS log: the same entries and the same transactions before and after.
- The test stand-in must answer as the real library does. One test double that returned an empty list where the library raises hid a bug for a day.

Not yet verified anywhere but a developer machine, as of this writing: the six migrations, the behaviour against a real Windows SSH server (error wording, permissions), and WMS delay during a telemetry backfill.

## 12. Known debt

- `remote_fetcher.py` is about 1,440 lines and does seven jobs; its main function is about 180 lines.
  The behaviour is tested and correct, but a change to one rule means reading all of it.
- There is no interface between the fetcher and the SSH library (section 10.3).
- A poll's outcome is passed by raising exceptions (`WaitingForFiles`, `LogKindSwitchedOff`); a returned result would be easier to extend.
- The folder is still named after the first log it read (`mnp_log_ingestion/remote`), while the kind rules live in `source_ingestion`.
- The status rule lives in the API file, so only the API can ask for it.

The owner decided on 18 Dec 2026 not to restructure now.
The right moment is just before a second route (section 10.3) or a third kind of log is built, and after the current code has run on a real server, so that a fault can be traced to one change.
