# Database ER Diagram

A visual map of the database so you can understand the data model at a glance.
This document is generated from the SQLAlchemy models under `app/persistence/models/` and the raw-SQL vector table in `app/persistence/vectorstore/pgvector.py`.
It is documentation only, so nothing here changes the running system.

## How to read this (beginner primer)

If you are new to database diagrams, read this short section first.

- **Table (entity):** a spreadsheet-like collection of rows.
  Each box in a diagram is one table, and the lines inside the box are its columns.
- **Primary Key (PK):** the column that uniquely identifies each row in a table.
  Here almost every table uses a `uuid` column named `id` as its PK.
- **Foreign Key (FK):** a column that points at the PK of another table, creating a link between them.
  Example: `chunks.job_id` points at `jobs.id`, so every chunk "belongs to" one job.
- **Cardinality (the crow's foot):** the shape at the end of a line tells you "how many".
  `||` means exactly one, and `o{` (the crow's foot) means zero-or-many.
  So `jobs ||--o{ chunks` reads as "one job has zero or many chunks".

### Solid vs dashed lines

This is the most important convention in this document.

- **Solid line (`--`) = a real, database-enforced foreign key.**
  The database itself guarantees the link and will cascade or null it on delete.
- **Dashed line (`..`) = a logical "soft" reference with no database constraint.**
  The link exists in the application's logic only.
  The biggest example is `customer_code`, the multi-tenant partition key that appears on almost every table but is a real foreign key in only one place.

## Big picture

The schema is built around two "spines" that hold everything together.

1. **The ingestion spine: `jobs.id`.**
   A `job` is one uploaded/ingested file.
   Deleting a job cascades and deletes all of its derived rows (chunks, entities, embedding queue items, log entries, log transactions).
2. **The tenant spine: `customer_code`.**
   Nearly every table carries a `customer_code` string so data is partitioned per customer.
   It is enforced as a foreign key only from `customer_display_names`, `logspace_presence` and `teams_tenant_bindings` into `customers`; everywhere else it is a soft convention.

The tables fall into eight subsystems: RAG documents/embeddings, WMS log ingestion, remote SSH log fetching, the customer registry, saved views, notifications, idempotency keys, and the warehouse analytics platform.

### Master overview (enforced foreign keys only)

This diagram shows only the real, database-enforced foreign keys, so you can see the true structural skeleton without clutter.

The nine `analytics_*` tables of subsystem 8 appear nowhere in it, and that is not an omission: they have no foreign keys at all. Every link they have is soft.

```mermaid
erDiagram
    jobs ||--o{ chunks : "has"
    jobs ||--o{ chunks_entity : "has"
    jobs ||--o{ embedding_queue : "has"
    jobs ||--o{ log_entries : "has"
    jobs ||--o{ log_transactions : "has"

    chunks ||--o{ chunks : "parent of"
    chunks ||--o{ embedding_queue : "queued as"
    chunks_entity ||--o{ embedding_queue : "queued as"

    log_transactions ||--o{ log_entries : "groups"

    log_ssh_sources ||--o{ log_ssh_file_checkpoints : "tracks"

    customers ||--o{ customer_display_names : "aliases"
    customers ||--o{ logspace_presence : "presence"
    customers ||--o{ teams_tenant_bindings : "Teams tenant"
    customers ||--o{ tenant_sites : "runs the sites"
    customers ||--o{ tenant_companies : "carries the companies"
    customers ||--o{ customers : "test space of"
    customers ||--o{ teams_test_modes : "people looking at test data"
    customers ||--o{ teams_triggers : "people's check triggers"
    teams_triggers ||--o{ teams_trigger_firings : "fired on issues"
    customer_notification_channels ||--o{ teams_triggers : "posted to by (SET NULL)"
    workflow_runs ||--o{ workflow_steps : "steps of a run"
    mcp_servers ||--o{ mcp_pinned_tools : "pinned tools of a server"

    notification_events ||--o{ notification_deliveries : "fans out to"
    customer_notification_channels ||--o{ notification_deliveries : "sent via"
    customer_notification_channels ||--o{ notification_channel_sites : "covers"
    customer_notification_channels ||--o{ notification_channel_posters : "chosen by"
```

### Tenant partitioning (`customer_code`, soft links)

`customer_code` is the multi-tenant key.
It is a real foreign key only from `customer_display_names`, `logspace_presence`, `teams_tenant_bindings`, `tenant_sites`, `tenant_companies` and `teams_test_modes` to `customers` (solid lines below).
On every other table it is a soft convention with no constraint (dashed lines below).

```mermaid
erDiagram
    customers ||--o{ customer_display_names : "FK (enforced)"
    customers ||--o{ logspace_presence : "FK (enforced)"
    customers ||--o{ teams_tenant_bindings : "FK (enforced)"
    customers ||--o{ tenant_sites : "FK (enforced)"
    customers ||--o{ tenant_companies : "FK (enforced)"
    customers ||--o{ teams_test_modes : "FK (enforced)"
    customers ||--o{ teams_triggers : "FK (enforced)"
    customers ||..o{ teams_conversation_turns : "soft"
    customers ||..o{ agent_runs : "soft"
    customers ||..o{ agent_traces : "soft"
    customers ||..o{ quota_windows : "soft"
    customers ||..o{ agent_in_flight : "soft"
    customers ||..o{ usage_daily : "soft"
    customers ||..o{ agent_usage_events : "soft"
    customers ||..o{ agent_focus_subjects : "soft"
    customers ||..o{ agent_pending_choices : "soft"
    customers ||..o{ workflow_runs : "soft"
    customers ||..o{ workflow_steps : "soft"
    customers ||..o{ tenant_secrets : "soft"
    customers ||..o{ mcp_servers : "soft"
    customers ||..o{ mcp_pinned_tools : "soft"
    customers ||..o{ mcp_action_approvals : "soft"

    customers ||..o{ jobs : "tenant key (soft)"
    customers ||..o{ log_entries : "tenant key (soft)"
    customers ||..o{ log_transactions : "tenant key (soft)"
    customers ||..o{ log_regroup_pending : "tenant key (soft)"
    customers ||..o{ log_regroup_runs : "tenant key (soft)"
    customers ||..o{ log_ssh_sources : "tenant key (soft)"
    customers ||..o{ log_ssh_file_checkpoints : "tenant key (soft)"
    customers ||..o{ log_ssh_fetch_runs : "tenant key (soft)"
    customers ||..o{ log_source_objects : "tenant key (soft)"
    customers ||..o{ handheld_events : "tenant key (soft)"
    customers ||..o{ handheld_sessions : "tenant key (soft)"
    customers ||..o{ handheld_devices : "tenant key (soft)"
    customers ||..o{ source_rejected_lines : "tenant key (soft)"
    customers ||..o{ saved_views : "tenant key (soft)"
    customers ||..o{ customer_notification_channels : "tenant key (soft)"
    customers ||..o{ notification_rules : "tenant key (soft)"
    customers ||..o{ notification_events : "tenant key (soft)"

    customers ||..o{ analytics_pending_windows : "tenant key (soft)"
    customers ||..o{ analytics_facts : "tenant key (soft)"
    customers ||..o{ analytics_fact_ledger : "tenant key (soft)"
    customers ||..o{ analytics_metrics : "tenant key (soft)"
    customers ||..o{ analytics_hourly_rollups : "tenant key (soft)"
    customers ||..o{ analytics_daily_rollups : "tenant key (soft)"
    customers ||..o{ analytics_monthly_rollups : "tenant key (soft)"
    customers ||..o{ analytics_tenant_state : "tenant key (soft)"
    customers ||..o{ analytics_quality_issues : "tenant key (soft)"
    customers ||..o{ analytics_feature_sets : "tenant key (soft)"
    customers ||..o{ analytics_predictions : "tenant key (soft)"
    customers ||..o{ analytics_forecast_runs : "tenant key (soft)"
    customers ||..o{ analytics_forecast_series : "tenant key (soft)"
    customers ||..o{ analytics_forecast_accuracy : "tenant key (soft)"
    customers ||..o{ analytics_at_risk_deliveries : "tenant key (soft)"
    customers ||..o{ analytics_at_risk_checks : "tenant key (soft)"
    customers ||..o{ analytics_at_risk_route_profiles : "tenant key (soft)"
    customers ||..o{ analytics_at_risk_settings : "tenant key (soft)"
    customers ||..o{ analytics_at_risk_tenant_state : "tenant key (soft)"
```

## Subsystem 1: RAG documents and embeddings

This is the core retrieval-augmented-generation pipeline.
A file becomes a `job`, the job is split into `chunks` (and richer `chunks_entity` rows), and each piece is queued in `embedding_queue` to be turned into a vector.
The vectors themselves live in a separate raw-SQL `embeddings` table (pgvector), keyed by an application-level string id rather than a foreign key.

```mermaid
erDiagram
    jobs {
        uuid id PK
        string customer_code "soft tenant key"
        string filename
        string mime_type
        string storage_key
        string document_type
        enum status "pending..completed/failed"
        int chunk_count
        text error
        datetime created_at
        datetime updated_at
    }

    chunks {
        uuid id PK
        uuid job_id FK "-> jobs.id (CASCADE)"
        uuid parent_id FK "-> chunks.id (self, CASCADE)"
        string chunk_type
        int index
        text text
        int token_count
        jsonb metadata
        string heading_breadcrumb
        datetime created_at
    }

    chunks_entity {
        uuid id PK
        uuid job_id FK "-> jobs.id (CASCADE)"
        string source_file
        int chunk_index
        text text
        text context_header
        text full_text
        array context_path
        int context_depth
        array page_numbers
        string chunk_type
        string profile
        int token_estimate
        datetime created_at
    }

    embedding_queue {
        uuid id PK
        uuid chunk_id FK "-> chunks.id (CASCADE, nullable)"
        uuid chunk_entity_id FK "-> chunks_entity.id (CASCADE, nullable)"
        uuid job_id FK "-> jobs.id (CASCADE)"
        enum status "pending/processing/done/failed"
        datetime created_at
    }

    embeddings {
        text id PK "app-level string key, no FK"
        vector embedding "pgvector, HNSW index"
        text text
        jsonb metadata
    }

    jobs ||--o{ chunks : "split into"
    jobs ||--o{ chunks_entity : "split into"
    jobs ||--o{ embedding_queue : "produces"
    chunks ||--o{ chunks : "parent of (hierarchical)"
    chunks ||--o{ embedding_queue : "queued as"
    chunks_entity ||--o{ embedding_queue : "queued as"
    chunks ||..o| embeddings : "vector (soft, by id)"
    chunks_entity ||..o| embeddings : "vector (soft, by id)"
```

Note: `embeddings` is created by raw SQL (not an ORM model) and holds the vector plus an HNSW cosine index.
Its `id` is a string that the application sets to the chunk or entity id, so the link is logical, not a database foreign key.

## Subsystem 2: M3 WMS log ingestion

This is the log-analysis pipeline for the M3 warehouse system.
Raw log lines are stored losslessly as `log_entries` (Stage 1), then derived into one row per API request/response cycle as `log_transactions` (Stage 2).
All three tables here are **range-partitioned by UTC day** (migration `a1f6d70b3e92`) - see "Daily partitioning" below.
One transaction groups many entries.
`log_regroup_pending` and `log_regroup_runs` coordinate the async re-derivation of "dirty" time windows.

```mermaid
erDiagram
    log_transactions {
        uuid id "inherited on rebuild, else uuid5; unique w/ started_at, NOT a PK"
        uuid job_id FK "-> jobs.id (CASCADE)"
        string customer_code "soft tenant key"
        bool sealed
        uuid flow_id "soft, future log_flow"
        datetime started_at
        datetime ended_at
        date date
        int duration_ms
        string user_name
        string company "nullable; the WMS company (M3 CONO) of the call"
        string warehouse
        string place_source "nullable; wms_reply = a sign-in tagged from the WMS reply, conflict = reply and next call disagreed (chunk 281)"
        string reqid
        string method
        string transaction_name
        string item_number
        string delivery_number
        string order_number
        enum status "success/soft/error/incomplete"
        text error_text
        int entry_count
        jsonb attributes "long-tail params"
        datetime created_at "first written"
        datetime updated_at "last written; what the notification cursor reads (S1)"
    }

    log_entry_assignment {
        uuid entry_id "soft -> log_entries.id (NO FK)"
        datetime entry_ts "copied from the entry; PARTITION KEY (UTC day)"
        uuid transaction_id "soft -> log_transactions.id (NO FK)"
        int seq "position within the transaction"
        string customer_code "soft tenant key"
        datetime assigned_at
    }

    log_entries {
        uuid id "unique w/ timestamp, NOT a PK"

        uuid job_id FK "-> jobs.id (CASCADE)"
        string customer_code "soft tenant key"
        string entry_hash "dedup, unique w/ customer_code + timestamp"
        string source_file
        int line_number
        datetime timestamp
        string level
        string thread
        string user_ctx
        enum entry_type "request/mi_call/sql/response/..."
        string mi_program
        string mi_transaction
        text message
        text raw_body
        jsonb fields
        datetime created_at
    }

    log_regroup_pending {
        uuid id PK
        string customer_code "soft tenant key"
        uuid job_id "soft -> jobs.id (no FK)"
        datetime range_start
        datetime range_end
        datetime consumed_at
        int attempts "retry budget"
        text last_error
        datetime last_attempt_at
        datetime abandoned_at "dead-lettered at max attempts"
        datetime available_at "backoff gate; DB clock"
        datetime created_at
    }

    log_stitch_checkpoint {
        string customer_code PK "one row per tenant"
        datetime stitched_through "head lane checkpoint - greatest-wins, never backwards"
        datetime updated_at
    }

    log_open_stream {
        uuid id PK
        string customer_code "soft tenant key"
        string server "18v: part of the stream key - thread ids are reused per app server"
        string thread "stream key, stored raw"
        string user_ctx "stream key, stored raw; NULLS NOT DISTINCT in the unique key"
        uuid transaction_id "soft -> log_transactions.id (no FK); entries reload via assignments"
        bool has_request
        datetime last_entry_ts "the reuse guard reads this"
        bool open_ts_is_null "durable stream position, four comparable parts"
        datetime open_ts
        string open_source_file
        int open_line_number
        bool is_current "the thread's stream a user-less line inherits"
        datetime created_at
        datetime updated_at "reaper TTL keys on this"
    }

    log_pending_request {
        uuid id PK
        string customer_code "soft tenant key"
        uuid entry_id "soft -> log_entries.id (no FK); the request line, re-read by id"
        string reqid
        string req_user
        datetime timestamp
        datetime created_at
    }

    log_regroup_runs {
        uuid id PK
        string customer_code "soft tenant key"
        enum status "running/completed/failed"
        string kind "finalize/full - a RUNNING full run pauses the tenant's workers"
        datetime range_start "NULL = whole history (chunk 70 ranged rebuild)"
        datetime range_end
        int windows
        int pending_consumed
        text error
        jsonb result
        datetime created_at
        datetime finished_at
    }

    log_transactions ||..o{ log_entry_assignment : "groups (soft, no FK)"
    log_entries ||..o| log_entry_assignment : "currently assigned (soft, no FK)"
    log_transactions ||..o| log_open_stream : "still open as (soft, no FK)"
    log_entries ||..o| log_pending_request : "awaits its work (soft, no FK)"
```

The grouper's saved state (`log_open_stream`, `log_pending_request`) is a self-cleaning cache, not truth: `log_transactions` and `log_entry_assignment` remain authoritative, every read of the cache is guarded, and a TTL reaper deletes rows the grouper stops touching.
The unique stream key is `(customer_code, server, thread, user_ctx)` with `NULLS NOT DISTINCT` (migration `b5e19f7c3a84`): thread ids are small integers reused by every app server process, so the server must be part of the key or one server's open conversation silently evicts the other's (section 18v).

### `log_entry_assignment` - why `log_entries` is now append-only

Stage 2 used to write the grouping result back onto `log_entries` (`transaction_id` / `seq`) and clear it again through an `ON DELETE SET NULL` cascade.
`transaction_id` is indexed, so every rewrite touched the heap *and* the index, and the unsealed tail is regrouped repeatedly before it seals.
Measured on production 2026-08-05: **105,838,123 updates at 0.0% HOT** on 1.9M rows - roughly 55 rewrites per row.
That was the write amplification, dead-tuple churn and vacuum pressure behind the outage.

Separating the current interpretation from the raw evidence fixes it.
**Both foreign keys were removed** (migration `f04b7c29ae13`) so the table can be partitioned by day.
A foreign key makes the referenced table's partitions impossible to remove - `DETACH PARTITION` and `DROP TABLE` both refuse while one exists - and retention *is* dropping partitions.
Removing them also made the hottest write path ~4x faster: 200k assignment inserts went from 1,060 ms (two FK triggers, 200,000 calls each) to 249 ms.

The cost is that deletes no longer cascade, so every path that removes entries or transactions clears the assignments explicitly: `logspace_cleanup.purge_logspace`, the full wipe and date-range delete in `logs.py`, and `regroup_all` / `regroup_incremental` / `regroup_window` in `derive_transactions.py`.

"At most one current assignment per entry" is now a `UNIQUE NULLS NOT DISTINCT (entry_id, entry_ts)` rather than a primary key.
Not a primary key, because PostgreSQL forces PK columns to `NOT NULL` and `entry_ts` must stay nullable (`log_entries.timestamp` is).
`NULLS NOT DISTINCT` is what preserves the guarantee for timestamp-less entries - a plain `UNIQUE` treats two NULLs as different.

The column order is load-bearing: `entry_id` FIRST. Measured on 300k rows, looking up by `entry_id` alone takes 0.046 ms with `(entry_id, entry_ts)` and **10.8 ms** with `(entry_ts, entry_id)` - a sequential scan, because `entry_id` is no longer seekable.
Three hot paths filter on `entry_id` with no time bound.

The `log_entries.transaction_id` / `seq` columns and their index are **gone** (migrations `d5b830e14f72`, `e93c47a15b08`).
`DROP COLUMN` is a catalog operation in PostgreSQL, not a rewrite - measured at 0.1s on a 48 MB table with the relfilenode unchanged - so there was no reason to defer it.
`log_entries` is now strictly insert-only: five consecutive regroups of the same window perform **0** row updates, against ~55 rewrites per row before.

Note: `log_transactions.flow_id` is a nullable hook for a future `log_flow` table and has no foreign key today.

### How `log_transactions.id` is decided

A transaction is deleted and rebuilt whenever Stage 2 re-stitches its time window, so its id has to survive that.

A NEW group gets `uuid5(customer_code + anchor entry hash)`, where the anchor is the REQUEST entry if the group has one and the earliest entry otherwise.
That is content-derived, and content changes: a backfilled file can add an earlier line, or supply the REQUEST line that failed to parse, which moves the anchor and therefore the id.
Measured on production, 1.3% of transactions have no REQUEST entry and are exposed to this.

So a REBUILT group does not recompute its id, it inherits one.
`regroup_window` reads `{entry_id -> transaction_id}` from `log_entry_assignment` before deleting those rows, and each rebuilt group reuses the id of the transaction that owned the plurality of its entries (`app/services/mnp_log_ingestion/pipeline/continuity.py`).
A merge keeps the larger contributor's id; a split keeps it for the larger half and the remainder mints a fresh one.

Two consequences worth stating, because the schema cannot enforce either:

- Only a transaction being rebuilt in that same window may have its id reused.
  `uq_log_transactions_id` is `UNIQUE NULLS NOT DISTINCT (id, started_at)` rather than unique on `id`, because a partitioned table requires the partition key inside the constraint.
  Two rows sharing an id but differing in `started_at` therefore land in different partitions and are accepted silently.
- For the same reason, one id may never be awarded to two rebuilt groups.

### Daily partitioning

`log_entries`, `log_transactions` and `log_entry_assignment` are range-partitioned by UTC day (migration `a1f6d70b3e92`).
They are the only tables cut by DAY: subsystem 8's tables are partitioned monthly and yearly, and `partitioning.py` now carries a per-table grain.
Everything below is about these three.
The keys are `timestamp`, `started_at` and `entry_ts` respectively; `app/persistence/partitioning.py` is the single source of truth for which table is cut on which column, and what a day's partition is called.

Retention was `DELETE` + `VACUUM`, both of which read the whole table - on a heap that reached 40 GB, on a disk with bad sectors.
It is now `DROP TABLE <partition>`: a file unlink, no row scan, nothing left to vacuum.
`log_entry_assignment` is co-partitioned with `log_entries` on the same grain deliberately, so a day's entries and that day's assignments are dropped together and retention can never strand one without the other.

Three consequences show up in the schema above.

**No table has a PRIMARY KEY any more.**
PostgreSQL requires a unique constraint on a partitioned table to contain every partition-key column, and silently forces PK columns to `NOT NULL`.
All three partition keys are nullable - the parser genuinely emits entries whose timestamp will not parse - so a PK would make those rows un-insertable.
Identity is a `UNIQUE NULLS NOT DISTINCT` instead: `(id, timestamp)`, `(id, started_at)`, `(entry_id, entry_ts)`.
The key is present but never first, for the same measured reason as `log_entry_assignment` above.
The ORM models still declare `primary_key=True` on the id column, but that is row identity for SQLAlchemy only - the DDL it implies is invalid here and is never used, because Alembic is the sole schema builder.

**`log_entries` dedup grew a column**: `(customer_code, entry_hash)` became `(customer_code, entry_hash, timestamp)`.
This stays a correct dedup key because `entry_hash` is a sha256 over the raw line *including* its millisecond timestamp text, so an identical replay parses to the same instant and routes to the same partition.
`parse_insert.py`'s `ON CONFLICT` must name all three columns or the insert fails outright.
The one way the two can disagree is a customer's display timezone being changed between ingests, which re-parses the same text to a different UTC instant.
That is now blocked: `PATCH /customers/{code}` refuses a timezone change with **409** once the tenant has entries, unless `allow_mixed_timezones=true` (see `app/services/timezone_change_guard.py`).

**Every table has a `DEFAULT` partition** catching NULL-key rows, which is what makes timestamp-less entries insertable at all.

Partitions are maintained by `app/services/workers/log_partition_worker.py`, hourly.
It provisions `log_partition_precreate_days` (14) of runway ahead of today and drops days past `log_partition_retention_days` (60).
Creation is the dangerous half - an insert into a day with no partition fails outright - so a creation failure logs CRITICAL and the remaining runway is reported on every tick.

Partition health is exposed on `GET /api/v1/logs/regroup/status` as an additive `partitions` block (`days_ahead`, `oldest_day`, `newest_day`, `retention_days`, `default_partition_rows`, `healthy`).
It is global rather than tenant-scoped, and rides on that endpoint only because the AUTO-POLL card already polls it.

Dropping sits behind three gates: the day is past retention, no OPEN `log_regroup_pending` window overlaps it, and **entries lag transactions by one day**.
That last one is the midnight rule.
A transaction spans at most the seal window, so one starting at 23:58 owns entries until ~00:13 the next day; dropping day N's entries while a day N-1 transaction still referenced them would leave that transaction rendering half-empty.
So `log_transactions` is dropped for day D and `log_entries` + `log_entry_assignment` only for day D-1.
The cost is one extra day of entry storage and the bound is exact, not a safety guess.

## Subsystem 3: Remote SSH log fetching

This subsystem pulls raw log files from customer servers over SSH.
A `log_ssh_source` is one remote server/directory to poll.
`log_ssh_file_checkpoints` remembers how far each remote file has been read (so re-fetches are incremental), and `log_ssh_fetch_runs` records each fetch attempt.

```mermaid
erDiagram
    log_ssh_sources {
        uuid id PK
        string customer_code "soft tenant key"
        string name "unique w/ customer_code"
        string host
        int port
        string username
        string private_key_path
        text private_key_enc
        string remote_log_dir
        string file_glob
        string log_format "kind of log in the folder; default m3_dotnet; fixed once created"
        bool enabled
        float poll_interval_seconds
        datetime last_ok_at
        text last_error
        text waiting_reason "why the last poll had nothing to fetch yet; null otherwise"
        string pending_start_mode "a start kept for the first file, seed or timestamp; null otherwise"
        timestamptz pending_start_from "the time of a kept timestamp start"
        datetime last_attempt_at "last fetch attempt (success or fail)"
        int consecutive_failures "circuit-breaker counter"
        datetime auto_disabled_at "set when breaker auto-disabled"
        datetime created_at
        datetime updated_at
    }

    log_ssh_file_checkpoints {
        uuid id PK
        uuid source_id FK "-> log_ssh_sources.id (CASCADE)"
        string customer_code "soft tenant key"
        string remote_path "unique w/ source_id"
        bigint last_size
        float last_mtime
        bigint last_offset
        datetime last_fetched_at
        string head_fingerprint "sha256 of file head; rotation guard"
        string consumed_checksum "crc32+adler32 of all bytes before last_offset; NULL for WMS"
    }

    log_ssh_fetch_runs {
        uuid id PK
        string customer_code "soft tenant key"
        uuid source_id "soft -> log_ssh_sources.id (no FK)"
        enum mode "incremental/timestamp/full"
        datetime requested_from
        enum status "running/completed/failed"
        enum phase "listing/fetching/regrouping/done"
        jsonb progress
        int files_considered
        int files_fetched
        bigint bytes_fetched
        int entries_ingested
        text error
        jsonb result
        datetime created_at
        datetime finished_at
    }

    log_ssh_sources ||--o{ log_ssh_file_checkpoints : "tracks per file"
    log_ssh_sources ||..o{ log_ssh_fetch_runs : "fetched by (soft)"
    log_ssh_sources ||..o{ log_source_objects : "downloaded from (soft)"
```

Note: `log_ssh_fetch_runs.source_id` is nullable and has no foreign key.
A null value means the run covered all enabled sources; otherwise it points at one source.

### `log_source_objects` - the fetch/parse handoff

One row is one contiguous byte range downloaded from a remote log file and saved to object storage, plus whether it has been parsed yet.
It exists so the SSH fetcher can stop parsing inline: the fetcher inserts this row and advances `log_ssh_file_checkpoints.last_offset` in **one transaction**, then releases the SSH connection and the per-host lock, and a separate worker (`app/services/workers/log_parse_worker.py`) leases the row and runs Stage 1.

The single transaction is load-bearing.
The checkpoint is a promise that everything behind it is handled; advancing it without this row would skip those bytes forever, and writing this row without advancing it would re-download them.

It also carries the retry budget that the fetch path previously lacked (`attempts` / `max_attempts` / `available_at` / `last_error`), giving it the same dead-letter semantics `log_regroup_pending` already has for Stage 2.

`source_id` deliberately has **no** foreign key: deleting an SSH source must never delete ingestion evidence, the same rule `log_ssh_fetch_runs.source_id` follows.
`job_id` is likewise a soft reference and is transitional - it disappears when `jobs` is retired from the log path.

```mermaid
erDiagram
    log_source_objects {
        uuid id PK
        string customer_code "soft tenant key"
        uuid source_id "soft -> log_ssh_sources.id (no FK)"
        string source_name "denormalized; survives a source rename/delete"
        string remote_path
        string log_format "copy of the source's kind; picks the ingestor"
        bigint start_offset
        bigint end_offset
        bigint observed_size
        float observed_mtime
        string head_fingerprint
        string content_sha256
        string storage_key "where the downloaded bytes live"
        string status "pending/leased/ingested/abandoned"
        int attempts
        int max_attempts
        datetime available_at "retry backoff gate"
        string lease_owner
        datetime lease_expires_at "crashed-worker recovery"
        text last_error
        uuid job_id "soft -> jobs.id (no FK), transitional"
        int entries_inserted
        datetime created_at
        datetime ingested_at
        datetime file_deleted_at
    }

    log_ssh_sources ||..o{ log_source_objects : "downloaded from (soft)"
    log_source_objects ||..o| jobs : "parsed into (soft, transitional)"
```

Deletion: `log_source_objects` has no job or tenant foreign key, so a tenant purge deletes it explicitly and unlinks the referenced files first (`app/services/logspace_cleanup.py`).
A **date-range** log delete deliberately leaves it alone - these rows describe byte ranges, not log dates.

### Handheld telemetry - a second kind of log

The handheld app writes its own log, one JSON object per line: a network call, a crash, a sign-in.
It is fetched like the WMS server log, through an SSH source and the `log_source_objects` queue, and the queue row's `log_format` sends it to its own ingestor (`app/services/source_ingestion/handheld_telemetry/`).
Nothing of it reaches `log_entries`, the stitch worker or the analytics tables.
A source can be created with this kind only where the setting `handheld_telemetry_sources_enabled` is on; it is off by default, so on a server these tables are empty until someone switches it on.

- `handheld_events` holds one row per line, and a line IS `(customer_code, session_id, seq)`: reading a file again, or its parts in another order, stores nothing twice.
- `handheld_sessions` is recomputed from the events of a session, and `handheld_devices` from the sessions of a handheld, so neither holds a value that a replay could change.
- `source_rejected_lines` keeps every line that could not be stored as a record, for any kind of log, because the downloaded bytes are deleted once a range is ingested.
- A handheld is not tied to a company or a site: `warehouse` is a value of each event, and `company` stays empty until it is filled from the WMS's own record of the same call (`req_id`).
- `handheld_events` is not partitioned: the only time a line carries is the handheld's own clock, which cannot be trusted to say which day a row belongs to.

```mermaid
erDiagram
    handheld_events {
        uuid id PK
        string customer_code "soft tenant key"
        string session_id "unique w/ customer_code, seq"
        bigint seq "unique w/ customer_code, session_id"
        string line_hash "sha256 of the line"
        datetime device_at "the handheld's own clock"
        datetime server_at "the WMS server's clock, when there was a reply"
        string level
        string event "area.action"
        string event_raw "the name as sent"
        string device_name "the serial; null on a line written before the app knew it"
        int device_number
        string user_name
        string warehouse
        string company "empty until filled from the WMS call"
        string transaction_name
        string app_version
        string req_id "soft -> log_transactions.reqid (no FK)"
        string http_method
        string path
        string api_method
        int status
        int total_ms
        int ttfb_ms
        int dns_ms
        int connect_ms
        int req_bytes
        int resp_bytes
        bool is_conn_reused
        string failure
        string exception
        string api_error_code
        jsonb attrs
        uuid source_object_id "soft -> log_source_objects.id (no FK)"
        string source_name
        int line_number "inside its byte range"
        datetime ingested_at
    }
    handheld_sessions {
        string customer_code PK "soft tenant key"
        string session_id PK
        string device_name "from the latest line that names a handheld; null while none does"
        int device_number
        string user_name "latest named"
        string warehouse "latest named"
        string app_version
        string server_url "the WMS server the handheld pointed at"
        string manufacturer
        string model
        string os_sdk
        string build
        datetime first_event_at
        datetime last_event_at
        int event_count
        string source_name "the source its latest line was fetched through"
        boolean is_on_other_server "points at another WMS server than most sessions of its source"
        bool has_conflicting_duplicates
        datetime updated_at
    }
    handheld_devices {
        string customer_code PK "soft tenant key"
        string device_name PK
        int device_number
        string manufacturer
        string model
        string app_version
        string last_user_name
        string last_warehouse
        int session_count
        datetime first_seen_at
        datetime last_seen_at
        datetime updated_at
    }
    source_rejected_lines {
        uuid id PK
        string customer_code "soft tenant key"
        string log_format "unique w/ customer_code, line_hash, reason"
        string line_hash "sha256 of the line"
        string reason
        text raw_text "capped at 8 KiB"
        uuid source_object_id "soft -> log_source_objects.id (no FK)"
        string source_name
        string remote_path
        int line_number
        datetime created_at
    }

    log_source_objects ||..o{ handheld_events : "stored from (soft)"
    log_source_objects ||..o{ source_rejected_lines : "refused in (soft)"
    handheld_sessions ||..o{ handheld_events : "summed up from (soft)"
    handheld_devices ||..o{ handheld_sessions : "summed up from (soft)"
```

Deletion: none of these four tables has a foreign key, so a tenant purge and the full wipe of a data space's logs (`DELETE /logs/data?confirm=true`) both delete them explicitly (`app/services/logspace_cleanup.py`).
Access (migration `c1e3a5b7d9f0`, chunk 365): all four are in the scoped data registry as "read only by a person who may see every site", so they carry the `agent_reader` row policy like every other registry table.
Retention: `handheld_events` rows are deleted in small batches by `ingested_at` (when the row was stored, never the handheld's clock) on the hourly partition worker tick, and the sessions and handhelds that lost events are recomputed or removed in the same transaction (`app/services/source_ingestion/handheld_telemetry/retention.py`).
Indexes `ix_handheld_events_ingested_at` and `ix_source_rejected_lines_created_at` serve those deletes.
Ingestion and retention of one data space take turns under a transaction-scoped advisory lock, so a session's count is never recomputed from events that lack the other's change.
The index `ix_handheld_sessions_customer_source` on `(customer_code, source_name, server_url)` finds the server a source usually shows, for the `is_on_other_server` mark.
The partial index `ix_handheld_events_customer_user` on `(customer_code, user_name, device_at)` serves "the events of one person in a time range"; it leaves out the lines written before anyone signed in.
The partial index `ix_handheld_events_app_start_server` holds one entry per app start with the WMS server the session pointed at, for the check that a source shows one server only.

## Subsystem 4: Customer registry

The tenant directory.
`customers` is the canonical list of tenants (each a "log space" of one `kind`: `permanent` or `disposable`), `customer_display_names` holds alternate display names per tenant, and `logspace_presence` records who is currently in a space.
A disposable owns a brand-new `customer_code` (1:1) and carries `owner_name` + `expires_at` (auto-purged when due); a permanent carries admin-set `name`/`description`/`environment` (`live`|`test`).
`inactive` is derived from `active=false`, not an `environment` value.
This is the one subsystem where `customer_code` is a real, enforced foreign key (into `customers`).

```mermaid
erDiagram
    customers {
        uuid id PK
        string customer_code UK "unique"
        string display_name
        string timezone "IANA tz"
        enum kind "permanent | disposable"
        string name "permanent-only"
        text description "permanent-only"
        enum environment "permanent-only: live | test"
        string test_of FK "nullable; a test space's live space -> customers.customer_code (SET NULL)"
        string owner_name "disposable-only"
        datetime expires_at "disposable-only: auto-purge"
        bool active
        bool notifications_enabled "per-tenant notifications switch; default false"
        datetime created_at
        datetime updated_at
    }

    customer_display_names {
        uuid id PK
        string customer_code FK "-> customers.customer_code (CASCADE)"
        string display_name "unique w/ customer_code"
        bool active
        datetime created_at
        datetime updated_at
    }

    logspace_presence {
        uuid id PK
        string customer_code FK "-> customers.customer_code (CASCADE)"
        string name "who is present; unique w/ customer_code"
        string note "optional"
        datetime since "server-set; TTL-swept"
    }

    customers ||--o{ customer_display_names : "has aliases"
    customers ||--o{ logspace_presence : "has presence"
```

## Subsystem 5: Saved views

A saved view is a stored analysis or filter snapshot that a user can name, assign, comment on, and close.
It is self-contained: the analysis state, the review comment thread, and the closure record all live in JSONB columns on the single `saved_views` table, so it has no foreign keys.

```mermaid
erDiagram
    saved_views {
        uuid id PK
        string customer_code "soft tenant key"
        text name
        string title
        text notes
        string saved_by
        string assignee
        string status "open/... "
        string due_date
        jsonb comments "append-only review thread"
        jsonb closure
        jsonb state "opaque analysis snapshot"
        datetime created_at
        datetime updated_at
    }
```

## Subsystem 6: Notifications and alerting

A data-driven alerting pipeline with a durable outbox so no alert is lost during an outage.
`notification_rules` decide WHEN to alert, `customer_notification_channels` decide WHERE alerts go, `notification_events` is the durable outbox of published alerts, and `notification_deliveries` tracks each (event x channel) send attempt with retries and backoff.

### Two switches, and both must be on

`customers.notifications_enabled` (migration `e4b28f5c9107`) is the SUBSYSTEM switch for a tenant; a rule's own `status` is the switch for that rule.
They mean different things, so they are separate columns: turning the subsystem off for a customer must not silently rewrite all their rules.
It replaced a deployment-wide env flag that was read ONCE at process boot to decide whether the worker task was ever created - a shape that made a UI toggle impossible rather than merely inconvenient, since flipping it at runtime had nothing to observe it.
The worker now always runs and reads the flag each tick, so a change takes effect within one poll interval with no restart.

One predicate, `app/services/notifications/tenant_gate.enabled()`, is applied in exactly three places, and they must never disagree:

- `NotificationRepository.list_active_rules` - a switched-off tenant's rules are not evaluated;
- `dispatcher._claim_due` - and its already-queued alerts stop going out, staying `pending` rather than being discarded, so re-enabling resumes them;
- `consumer_cursors.notifications_position` - and its frozen cursors do not hold retention hostage.

The third is the dangerous one and is the reason the predicate is shared rather than copied.
A switched-off customer keeps rules whose `status` is still active, so their `cursor_at` simply stops advancing.
Publishing that frozen minimum would pin partition retention for the WHOLE INSTANCE, because retention gates drops on it - one tenant's notification preference would quietly stop the disk being reclaimed.
A disabled tenant is not a slow reader; it is not a reader.

Streaming rules read `log_transactions` **incrementally**, via `notification_rules.cursor_at` (migration `c7a02f68b1d4`).
The cursor is a `log_transactions.updated_at` - the LAST-WRITE time, not `started_at` which is when the log line happened.
It read `created_at` until S1. Sealing became an explicit UPDATE, which does not refresh `created_at`, so a sealed row would have fallen permanently behind the cursor and `stability.py`'s `incomplete AND sealed` alert could never have fired.
That distinction is load-bearing: a week-old file backfilled today produces rows with an old `started_at` but a new `created_at`, so a cursor on `started_at` would silently never see them.
`log_transactions` carries a composite `(customer_code, updated_at)` index for exactly this (migration `c4e17b9d5a83`), matching both the filter and the sort.
The older single-column `created_at` index (`b3d914c7ea52`) is retained but no longer serves the feed.
Because the table is partitioned, both had to be built per-partition and attached, since PostgreSQL refuses `CREATE INDEX CONCURRENTLY` on a partitioned parent.

The engine never reads closer to the present than `notification_cursor_lag_seconds`.
`created_at` is stamped when Python builds the row rather than when Postgres commits it, so a long Stage 2 transaction can commit a row whose timestamp already sits behind the cursor; without the lag that row is never read, and dedupe cannot recover something never seen.
Dedupe by `dedup_key` remains as the safety net - the cursor prevents re-reading, dedupe prevents re-sending.

Streaming rules also skip transactions that are still changing.
Stage 2 rebuilds its unsealed tail every cycle, so an `incomplete` transaction (REQUEST seen, no RESPONSE yet) routinely becomes `success` minutes later - and because `dedup_key` is stable per (rule, transaction), an alert fired on the in-flight version could never be corrected.
So `incomplete` is held until `sealed`; `error`, `soft` and `success` alert immediately, since delaying them by the 15-minute seal window would defeat the point of alerting.
Set `notification_alert_only_sealed` to require a seal for every status.
The gate is applied in SQL (`app/services/notifications/rules/stability.py`) because every Stage 2 rebuild refreshes `created_at`, so an in-flight transaction would otherwise re-enter the cursor feed on every tick until it sealed.

Digest (window) rules do not use the cursor at all; they summarise a completed interval and keep their own `rule:{id}:window:{n}` dedup key.

Delivery is paced.
`customer_notification_channels.config` may carry `{"max_per_minute": N}`, overriding `notification_channel_max_per_minute`; the budget is measured by counting `notification_deliveries` already delivered inside the window, so it stays correct across restarts and worker processes without a counter table.
A delivery beyond the budget is **rescheduled, never dropped**, and is not a failure - `attempts` is untouched and no error is recorded, or 50 quiet deferrals would dead-letter a perfectly good alert.
The drain also claims round-robin across tenants, so one tenant's flood no longer fills every batch while another's single alert waits.
An HTTP 429 raises `ChannelRateLimited` carrying the server's own `Retry-After`, which is honoured instead of the generic backoff ladder and likewise does not consume the retry budget.

Pacing protects the webhook; a per-rule **burst cap** protects the person reading the channel, since 500 cards delivered slowly is still 500 cards.
Past `notification_rule_burst_cap` (overridable per rule with `{"burst_cap": N}` in `match`), further deliveries are created with status **`suppressed`** rather than `pending` - recorded, never claimed by the drain, and represented by one rollup summary card per completed window.
Suppressed rows are deliberately created rather than skipped: the rule cursor has already moved past those transactions, so nothing else would record what the summary covered.
Rollup summaries carry their rule's id for provenance but are exempt from the cap by event type - otherwise the cap would suppress the very card reporting the suppression.

Only channel types that can actually deliver may be configured.
`POST /{customer}/channels` refuses a type that is registered but unimplemented (Slack, WhatsApp), separately from one it has never heard of, since those need different reactions from the caller.
Any such channel that already exists dead-letters on its FIRST attempt rather than after 50: a missing implementation is permanent, unlike a disabled channel someone may re-enable.

### `consumer_cursors` - retention must not outrun its readers

`consumer_cursors` holds one row per incremental reader of `log_transactions`: `consumer` (the name), `position` (a write-time watermark meaning "everything strictly before here is consumed") and `updated_at` (a heartbeat).
Analytics still measures its own frontier on `log_transactions.created_at` (`consume.py:_FRONTIER_COLUMN`); S3 moves that to `updated_at` as well, and until it does the two readers deliberately track different columns.

The partition worker already refuses to drop a day Stage 2 has not finished stitching.
It now also refuses to drop a day a live consumer has not finished READING - `days_blocked_by_consumers`, gated on the minimum position across the registry.
Without it, dropping day 70 while a reader sits at day 70 destroys that data permanently and the reader simply skips the gap.

This is deliberately separate from a subsystem's INTERNAL cursors.
`notification_rules.cursor_at` tracks each rule independently, because one rule being replayed must not drag another's position; what notifications publishes here is the minimum across its active rules - the oldest data the subsystem as a whole still needs.

The analytics reader follows exactly that pattern under the name `analytics:warehouse-v1`.
Its internal cursor is `analytics_tenant_state.source_write_frontier`, one per tenant, and what it publishes here is the MINIMUM across tenants.
Per-tenant is not an optimisation: this table holds one row per consumer while retention is global, so a tenant that is far ahead would otherwise advance the position past a tenant that is far behind, and the partition worker would drop source partitions the lagging tenant had never read.
A tenant that has processed nothing has a NULL frontier and suppresses publishing entirely, because SQL's `MIN` would otherwise skip it and publish a claim that is too far ahead.

A consumer that stops reporting for `consumer_cursor_stale_after_seconds` (24 h) is treated as gone: it stops blocking retention and is logged CRITICAL.
That is the survivable failure - blocking forever fills the disk, which is a total outage, while losing data for one dead consumer is contained - but it is made loud rather than silent.
The table is created empty and nothing is backfilled: an invented position would assert that a consumer has read data it never saw, and retention would believe it.

```mermaid
erDiagram
    customer_notification_channels {
        uuid id PK
        string customer_code "soft tenant key"
        string channel_type "teams/slack/whatsapp"
        string name "unique w/ customer_code+type"
        jsonb config "transport settings; a secret value is a reference into tenant_secrets"
        bool enabled
        string created_by "Entra object id of who connected it (chunk 250); null = only an Admin manages it"
        string company "company the channel may receive results about (chunk 306a); null = not scoped"
        bool all_sites "covers every site of the company (chunk 306a)"
        bool gets_web_alerts "web app alerts come here (chunk 306a); true for channels made before and by the web app"
        datetime created_at
        datetime updated_at
    }

    notification_channel_sites {
        uuid channel_id PK,FK "customer_notification_channels (CASCADE)"
        string site_id PK "a site the channel covers; read while all_sites is false"
    }

    notification_channel_posters {
        uuid channel_id PK,FK "customer_notification_channels (CASCADE)"
        string kind PK "person | role"
        string value PK "Entra object id or role code allowed to choose the channel"
    }

    notification_rules {
        uuid id PK
        string customer_code "soft tenant key"
        string name
        text description
        string rule_type "status_match/text_match/digest"
        jsonb match "evaluator params"
        string severity
        jsonb target_channel_ids
        string status "draft/active/inactive"
        datetime cursor_at "how far this rule has read (log_transactions.updated_at); NULL = never run"
        datetime created_at
        datetime updated_at
    }

    notification_events {
        uuid id PK
        string dedup_key UK "idempotency, unique"
        string customer_code "soft tenant key"
        uuid rule_id "soft -> notification_rules.id (no FK)"
        string event_type
        string severity
        string title
        text summary
        jsonb payload "rendered on every retry"
        jsonb target_channel_ids
        datetime created_at
    }

    notification_deliveries {
        uuid id PK
        uuid event_id FK "-> notification_events.id (CASCADE)"
        uuid channel_id FK "-> customer_notification_channels.id (SET NULL)"
        string channel_type "denormalized"
        string status "pending/delivered/failed/dead"
        int attempts
        datetime next_attempt_at
        text last_error
        datetime delivered_at
        datetime created_at
    }

    notification_events ||--o{ notification_deliveries : "fans out to"
    customer_notification_channels ||--o{ notification_deliveries : "sent via"
    customer_notification_channels ||--o{ notification_channel_sites : "covers"
    customer_notification_channels ||--o{ notification_channel_posters : "chosen by"
    notification_rules ||..o{ notification_events : "raised by (soft)"
```

Note: `notification_events.rule_id` records which rule raised the event (provenance) but has no foreign key, so an event survives even if its rule is later deleted.

## Subsystem 7: Idempotency keys

Server-side de-duplication for mutating POSTs (see `app/middleware/idempotency.py`).
A client sends an `Idempotency-Key` header; the first request is recorded here and its JSON response cached, so a retry or double-submit with the same key replays the stored response instead of duplicating the side effect.
Self-contained (no foreign keys); tenant-scoped by `customer_code`, with `UNIQUE(customer_code, idem_key)` as the atomic de-dup guard and `expires_at` for TTL cleanup.

```mermaid
erDiagram
    idempotency_keys {
        uuid id PK
        string customer_code "soft tenant key"
        string idem_key "client Idempotency-Key (unique per tenant)"
        string method
        string path
        string request_fingerprint "sha256(method|path|body)"
        string status "in_progress/completed"
        int response_status "cached response (null until completed)"
        jsonb response_body
        datetime created_at
        datetime completed_at
        datetime expires_at "TTL"
    }
```

## Subsystem 8: Warehouse analytics platform

Aggregates the derived `log_transactions` into metrics a user defines from the interface.
Nine tables, added by migration `a7c31f9e2b48` (Phase 1 of `docs/analytics-ml-architecture/final_architecture.md`), plus the registries, settlements and lookups that later chunks added, and the five ML and forecasting tables described in their own section below.

**It has no foreign keys at all.**
Not one, anywhere - which is why it contributes nothing to the master overview above.
`customer_code` is a soft tenant key here exactly as it is on the log tables, and `definition_id` and `source_transaction_id` are soft references too.
That is deliberate: five of these tables are partitioned, and a foreign key from a partitioned child made the log partitions undroppable once already (see `log_entry_assignment` above).
The cost is that a tenant purge must delete from every one of them explicitly, because nothing cascades on their behalf.

**Why the design is unusual.**
`log_transactions` is not append-only: 98.7% of rows are rewritten after they are first written, because a transaction is stitched from ~15 log lines and a late line rebuilds it.
So the analytics worker cannot add numbers up as they arrive - a rebuilt row would be counted twice.
Instead it compares a whole time RANGE against what it previously recorded, and applies the difference.
That is what makes `analytics_facts` one row per transaction rather than an append-only stream, and what makes `source_version_hash` load-bearing: a matching fingerprint means a recheck writes nothing at all.

**Two tables that look redundant and are not.**
`analytics_facts` holds each transaction's CURRENT contribution; `analytics_fact_ledger` holds every version of it, append-only.
Without the ledger a rebuild overwrites history, so a machine-learning training set could not be reproduced months later once the raw entries had been dropped at 60 days.

```mermaid
erDiagram
    analytics_pending_windows {
        uuid id PK
        string customer_code "soft tenant key"
        uuid job_id "nullable, no FK"
        datetime range_start "event-time bounds, padded"
        datetime range_end
        datetime consumed_at "null = still open"
        int attempts "dead-letter tracking"
        text last_error
        datetime last_attempt_at
        datetime abandoned_at
        datetime available_at "backoff gate, DB clock only"
        datetime created_at
    }

    analytics_transaction_registry {
        uuid id PK
        string customer_code "soft tenant key"
        string transaction_name "NOT NULL; the unnamed probes get no row, their rule is in code"
        bool capture "gates whether a fact exists at all; irreversible, defaults TRUE"
        bool show "gates whether facts reach charts; free and retroactive, defaults FALSE"
        bool expand "gates R4 per-record rows, defaults FALSE; ON backfills via tickets (18x)"
        datetime first_seen_at
        datetime reviewed_at "NULL = still at defaults, needs review"
        string reviewed_by
    }
    analytics_field_registry {
        uuid id PK
        string customer_code "soft tenant key"
        string method
        string source "request | response | mi_result"
        string field "the NAME only; this table has nowhere to put a value"
        bool captured "FALSE for anything discovered rather than approved"
        datetime first_seen_at
        datetime last_seen_at
        int seen_count
        datetime reviewed_at
        string reviewed_by
    }
    %% chunk 108: meaning is per NAME, not per name-per-method. `EmployeeName` is on 44 methods live
    %% and means one thing; describing it 44 times is why nobody ever described it at all.
    analytics_field_meanings {
        uuid id PK
        string customer_code "soft tenant key"
        string field "the namespaced name, as a metric addresses it after attr:"
        text description "a sentence somebody new would understand"
        string unit "units | ms | kg; set for a measure or a level, null for a name"
        string kind "measure | level | slice | noise; NULL = nobody has decided, which is not noise"
        datetime reviewed_at
        string reviewed_by
        datetime created_at
        datetime updated_at
    }
    %% chunk 117: a settlement turns the many call rows sharing a key into ONE row, by rules a person
    %% writes. A pick-list release is confirmed in several calls with the expected quantity on every
    %% one; release 540551 picked 9 and summed to 17. Definition and rows, like the lookups.
    analytics_settlements {
        uuid id PK
        string customer_code "soft tenant key"
        string name "addressed as a source; no ':' or '.'"
        text description
        jsonb definition "reads, key, carry, values[{name, rule, field, statuses, only, left, right, op, right_value}]"
        bool enabled "off = declared but not maintained; rows are kept as history"
        string created_by
        datetime created_at
        datetime updated_at
    }
    %% one row per company and distinct key of one settlement (chunk 292: a key is a WMS company's
    %% own number); recompute-and-replace whenever a call for the key
    %% arrives. Shaped like a fact row so the existing group-by and lookups read it unchanged.
    analytics_settled_rows {
        uuid id PK
        string customer_code "soft tenant key"
        string settlement "the settlement's name"
        string key "key parts joined by a unit separator; UNIQUE with settlement and company, NULLS NOT DISTINCT"
        jsonb key_parts
        datetime event_time "when the key was first seen: a release counts in the hour it began"
        date business_date
        string method
        string transaction_name
        string company "nullable; the WMS company of the calls behind the row (chunk 228), part of the unique key since chunk 292"
        string warehouse
        string item_number
        string delivery_number
        string lot_number
        string user_name
        jsonb attributes "every carried field and settled value, numbers as strings like a fact's"
        int calls "how many calls stood behind the row when last settled"
        datetime settled_at
    }
    %% 18y: + source column (transaction | record) - which fact table the metric folds and reads
    analytics_metrics {
        uuid id PK
        string customer_code "soft tenant key"
        string name "unique per tenant"
        text description
        jsonb dimensions "fact-row fields to group by"
        jsonb measures "name + aggregation + field + classification and status filters"
        jsonb filter "row filter, notably the method allow-list"
        jsonb grains "hourly/daily/weekly/monthly"
        string status "draft/active/inactive"
        date backfilled_through "null = no history yet"
        string created_by
        datetime created_at
        datetime updated_at
    }

    %% chunk 77: ix_analytics_facts_customer_txn_event (customer_code, transaction_name, event_time)
    %% serves the registry console's per-transaction fact count and span
    %% chunk 343: ix_analytics_facts_count_session (customer_code, warehouse, item_number,
    %% attributes->>'Location', attributes->>'InventoryNumber') WHERE method = 'ReportCount'
    %% serves the stock agent's read of a count session's lots by their full key
    analytics_facts {
        uuid id "ORM row identity only, NOT a PK"
        string customer_code "soft tenant key"
        uuid source_transaction_id "soft ref to log_transactions"
        datetime source_started_at "the source row's own partition key"
        string source_version_hash "matching = write nothing"
        bigint revision
        datetime event_time "PARTITION KEY, monthly, nullable"
        date business_date "tenant-LOCAL day"
        int duration_ms
        string method "49 values"
        string transaction_name "22 values"
        string transaction_type
        string status
        string item_number
        string lot_number
        string order_number
        string delivery_number
        string company "nullable; the WMS company (M3 CONO) of the source transaction, chunk 226"
        string warehouse
        string warehouse_id
        string from_location
        string to_location
        string user_name
        string device_id
        string device_name
        numeric quantity "NUMERIC, never float"
        string quantity_classification "pick/attempt/correction/..."
        jsonb attributes "the long tail"
        datetime created_at "write time; the retention cursor reads this"
    }

    analytics_fact_ledger {
        uuid id "ORM row identity only, NOT a PK"
        string customer_code "soft tenant key"
        uuid source_transaction_id "soft ref to log_transactions"
        datetime source_started_at
        string source_version_hash
        bigint revision "one row per version"
        datetime recorded_at "PARTITION KEY, monthly, NOT NULL"
        text reason "why this version was written"
        datetime event_time
        date business_date
        string company "nullable; as on analytics_facts, chunk 226; older versions are backfilled"
        numeric quantity
        jsonb attributes
    }

    analytics_hourly_rollups {
        uuid id "ORM row identity only, NOT a PK"
        string customer_code "soft tenant key"
        uuid definition_id "soft ref to analytics_metrics"
        string measure_name "one row PER MEASURE"
        datetime bucket_start "PARTITION KEY, daily, NOT NULL"
        string company "nullable; the WMS company of the row's facts, chunk 232"
        string warehouse "nullable; with company, the place the row belongs to"
        string dim1 "positional, read via the definition"
        string dim2
        string dim3
        string dim4
        numeric sum_value "additive role"
        bigint count_value "additive role"
        numeric sum_sq "additive role"
        numeric min_value "additive role"
        numeric max_value "additive role"
        jsonb histogram "20-bucket log histogram"
        datetime computed_at
    }

    analytics_daily_rollups {
        uuid id "ORM row identity only, NOT a PK"
        string customer_code "soft tenant key"
        uuid definition_id "soft ref to analytics_metrics"
        string measure_name
        date business_date "PARTITION KEY, yearly, tenant-LOCAL"
        string company "nullable; the WMS company of the row's facts, chunk 232"
        string warehouse "nullable; with company, the place the row belongs to"
        string dim1
        string dim2
        string dim3
        string dim4
        numeric sum_value
        bigint count_value
        numeric sum_sq
        numeric min_value
        numeric max_value
        jsonb histogram
        datetime computed_at
    }

    analytics_monthly_rollups {
        uuid id PK
        string customer_code "soft tenant key"
        uuid definition_id "soft ref to analytics_metrics"
        string measure_name
        date month_start "NOT partitioned: ~300K rows at 5 years"
        string company "nullable; the WMS company of the row's facts, chunk 232"
        string warehouse "nullable; with company, the place the row belongs to"
        string dim1
        string dim2
        string dim3
        string dim4
        numeric sum_value
        bigint count_value
        numeric sum_sq
        numeric min_value
        numeric max_value
        jsonb histogram
        datetime computed_at
    }

    analytics_tenant_state {
        uuid id PK
        string customer_code "UNIQUE: exactly one row per tenant"
        datetime analytics_watermark "copy freshness: how far I have folded"
        datetime source_watermark "same snapshot, so the two cannot disagree"
        datetime source_write_frontier "F6: max source created_at folded; published as a MIN across tenants"
        datetime history_starts_at "EARLIEST folded event_time; what the no-backfill notice reads"
        numeric unsealed_share "settledness: still due to move?"
        datetime oldest_unsealed_at
        int open_tickets
        int abandoned_tickets
        bigint quarantined_rows
        bigint facts_total
        bigint record_facts_total "18x: record grain volume, incremental"
        bigint revision "ONE authoritative revision, for cache validation"
        datetime last_cycle_at
        text last_error
        datetime updated_at
    }

    analytics_quality_issues {
        uuid id "ORM row identity only, NOT a PK"
        string customer_code "soft tenant key"
        datetime detected_at "PARTITION KEY, monthly, NOT NULL"
        uuid source_transaction_id "nullable: identity may be unreadable"
        datetime source_started_at
        string reason "short code, so it can be grouped"
        text detail
        jsonb observed "what was seen, for after the raw row expires"
    }

    analytics_metrics ||..o{ analytics_hourly_rollups : "definition_id (soft)"
    analytics_metrics ||..o{ analytics_daily_rollups : "definition_id (soft)"
    analytics_metrics ||..o{ analytics_monthly_rollups : "definition_id (soft)"
    log_transactions ||..o{ analytics_facts : "source_transaction_id (soft)"
    log_transactions ||..o{ analytics_fact_ledger : "source_transaction_id (soft)"
    analytics_facts ||..o{ analytics_fact_ledger : "every version of a fact (soft)"
```

### ML and the demand forecast

Five more tables, still without a single foreign key.
Two came with M1 (`b7e34c9a2f58`): `analytics_feature_sets` pins a reproducible training set to an instant on the ledger, and `analytics_predictions` holds one model output per subject, horizon, model version and target instant.
Three came with the demand forecast (`d8f3a1c2e7b4`), which also widened `analytics_predictions` with what it measures (`metric`), at what grain (`grain`), the interval (`p10`, `p90`) and the scoring fields (`actual`, `abs_error`, `scored_at`).

The forecast reads history from `analytics_settled_rows` (the `pick_release` settlement), writes predictions, and once a target bucket has closed writes the actual back onto the same row.
`analytics_forecast_accuracy` is recomputed from those scored rows every night; `analytics_forecast_series` is the latest word on each forecasted thing so the items page is one index walk; `analytics_forecast_runs` is the ledger of passes.
A tenant purge deletes from all five explicitly (`logspace_cleanup.py`).

```mermaid
erDiagram
    analytics_feature_sets {
        uuid id PK
        string customer_code "soft tenant key"
        string name
        datetime pinned_at "which ledger versions: newest recorded_at at or before this"
        string code_version
        string content_hash "so a rebuild can be CHECKED"
        int row_count
        jsonb feature_names
        text notes
        datetime built_at
    }

    analytics_predictions {
        uuid id PK
        string customer_code "soft tenant key"
        string company "the WMS company forecast for; null for a whole data space"
        string warehouse "nullable; the warehouse of a site's own item or transaction forecast (chunk 295), part of the unique key"
        string metric "lines | units | pickers"
        string grain "hour | day | week | month"
        string subject_kind "total | warehouse | transaction_name | item_number | site_item_number | site_transaction_name"
        string subject
        string horizon "label: 1d, 0w, 2m"
        string model_version
        datetime target_at "the instant the bucket starts, UTC"
        datetime predicted_at
        numeric value "p50"
        numeric p10
        numeric p90
        numeric actual "written when the bucket has closed"
        numeric abs_error
        datetime scored_at
        jsonb detail "model, backtest, classification, partial"
        uuid feature_set_id "soft"
        uuid run_id "soft"
        datetime created_at
    }

    analytics_forecast_runs {
        uuid id PK
        string customer_code "soft tenant key"
        string company "the WMS company forecast for; null for a whole data space"
        string status "queued | running | completed | skipped | failed"
        string trigger "nightly | manual"
        date as_of_date "last day learned from"
        string model_version
        datetime started_at
        datetime finished_at
        int points_written
        int scored
        text error
        jsonb detail "history bounds, ramp trimmed, series counts, warnings"
        datetime created_at
    }

    analytics_forecast_series {
        uuid id PK
        string customer_code "soft tenant key"
        string company "the WMS company forecast for; null for a whole data space"
        string warehouse "nullable; the warehouse of a site's own item or transaction forecast (chunk 295), part of the unique key"
        string metric
        string grain
        string subject_kind
        string subject
        string classification "smooth | intermittent | lumpy | erratic | insufficient"
        string model "winning candidate, null when unforecast"
        numeric backtest_wape
        int history_days
        int active_days_28d
        numeric volume_28d "keyset order for the items page"
        uuid last_run_id "soft"
        datetime updated_at
    }

    analytics_forecast_accuracy {
        uuid id PK
        string customer_code "soft tenant key"
        string company "the WMS company forecast for; null for a whole data space"
        string warehouse "nullable; the warehouse of a site's own item or transaction forecast (chunk 295), part of the unique key"
        string metric
        string grain
        string subject_kind
        string subject
        string horizon
        string model_version
        date window_start
        date window_end
        int n
        numeric mae
        numeric wape
        numeric mape "over non-zero actuals only"
        int mape_n
        numeric bias "predicted minus actual"
        datetime computed_at
    }

    analytics_feature_sets ||..o{ analytics_predictions : "feature_set_id (soft)"
    analytics_forecast_runs ||..o{ analytics_predictions : "run_id (soft)"
    analytics_forecast_runs ||..o{ analytics_forecast_series : "last_run_id (soft)"
    analytics_settled_rows ||..o{ analytics_predictions : "history read, actual written back (soft)"
    analytics_predictions ||..o{ analytics_forecast_accuracy : "recomputed from scored rows (soft)"
```

Unique keys: `analytics_predictions (customer_code, company, warehouse, metric, grain, subject_kind, subject, horizon, model_version, target_at)`, `analytics_forecast_series (customer_code, company, warehouse, metric, grain, subject_kind, subject)`, `analytics_forecast_accuracy (… , horizon, model_version)`, each NULLS NOT DISTINCT.
Since chunk 295 the three keys also hold `warehouse` (NULLS NOT DISTINCT): a row with a warehouse is that site's own forecast of an item or a transaction type, a row without one is company-wide.
Since `e7a3c5d9b1f4` a forecast is made per company: all four tables carry `company`, and two companies of one data space keep their own row for the same subject.
Read indexes: `ix_analytics_predictions_read (customer_code, metric, grain, subject_kind, subject, target_at, predicted_at DESC)` serves the newest-per-target read; `ix_analytics_predictions_score (customer_code, target_at)` the nightly re-score; `ix_analytics_forecast_series_volume` the items page.

### Deliveries at risk

Five more tables, still without a foreign key, from migration `e9a4c7d21f36` (chunks 143 to 150, `app/persistence/models/analytics_at_risk.py`).
The board of deliveries behind their route's rhythm before the van leaves: `analytics_at_risk_deliveries` is one row per delivery per departure date, written by the at-risk worker every minute (progress, tier, history, the van clock, outcome) except the five `check*` columns, which the API writes when a person marks the delivery as checked.
`analytics_at_risk_checks` is the acknowledgement ledger, append-only; `analytics_at_risk_route_profiles` is what each route's closed deliveries taught on one day; `analytics_at_risk_settings` is the tenant's floors (no row means the defaults); `analytics_at_risk_tenant_state` is one read for `/status`.
The board is assembled from the `delivery_route` settled rows (departure, route, customer), the `pick_release` settled rows grouped by delivery, the `pick line` lookup read from a delivery number to its lines, and the facts of three package methods.
Since chunk 292 `analytics_lookup_values` carries `company` (nullable; the WMS company of the call that told the value) and is unique on `(customer_code, company, lookup, key, attribute, valid_from)`, NULLS NOT DISTINCT.
Two indexes on existing tables serve those reads: `ix_analytics_lookup_values_lookup_attr_value (customer_code, lookup, attribute, value)` and `ix_analytics_facts_customer_method_event (customer_code, method, event_time)`.
A tenant purge deletes from all five explicitly (`logspace_cleanup.py`).

```mermaid
erDiagram
    analytics_at_risk_deliveries {
        uuid id PK
        string customer_code "soft tenant key"
        string delivery_number
        date departure_date "tenant-local, part of the key; updated in place when the WMS moves it"
        datetime departure_at
        string route
        string customer_name
        string customer_number
        string company "nullable; the WMS company of the route rows, chunk 229"
        string warehouse "the site the route rows carry; NULL on rows closed before d3b7e9f1a2c4"
        string tier "none | watch | at_risk | late"
        string max_tier "highest ever reached"
        datetime first_flagged_at
        string first_flagged_tier
        jsonb tier_history "appended on every change"
        datetime usual_ready_at "when this delivery's van is usually ready: the route's learned time of day, or the WMS departure (d5e6f7a8b9c0)"
        string usual_ready_source "learned | wms_departure"
        int lines_expected "NULL when the lookup never saw the lines"
        int lines_confirmed
        int lines_picked
        int lines_short
        int packages_created
        int packages_loaded
        datetime last_pick_at
        datetime last_load_at
        datetime route_loading_from "the first package scanned onto the route's dock on the departure day: loading started (d5e6f7a8b9c0)"
        datetime route_loaded_at "the last package scanned onto the route's dock on the departure day: the van ready, the nearest real departure (b3c4d5e6f7a8)"
        bool reconstructed "written by the backfill from the logs after the fact; kept out of the accuracy score (c4d5e6f7a8b9)"
        bool loading_expected "false on a route that never scans a load; picking alone decides (f1c2d3e4a5b6)"
        jsonb transaction_names "the picking screens the lines went through; GIN-indexed (a2b3c4d5e6f7)"
        string status "open | closed"
        datetime closed_at
        string outcome "loaded_in_time | loaded_late | never_loaded | picked_in_time | picked_late | unknown"
        numeric outcome_lead_min "WMS departure minus last load; negative when late"
        datetime checked_at "API-written"
        string checked_by "API-written"
        text check_note "API-written"
        string checked_tier "API-written; a higher tier later re-opens"
        int reopened_count
        string rule_version
        datetime last_evaluated_at
        datetime created_at
        datetime updated_at
    }
    analytics_at_risk_checks {
        uuid id PK
        string customer_code "soft tenant key"
        uuid delivery_id "soft -> analytics_at_risk_deliveries.id"
        string delivery_number
        date departure_date
        string company "nullable; the delivery's WMS company when checked"
        string warehouse "nullable; the delivery's warehouse when checked"
        string action "checked | unchecked | reopened"
        string tier
        string actor "self-declared web name or Teams display name"
        text note
        datetime at
    }
    analytics_at_risk_route_profiles {
        uuid id PK
        string customer_code "soft tenant key; unique with company, warehouse, route, as_of_date (nulls not distinct)"
        string route
        string company "nullable; the WMS company of the place, filled once deliveries carry it"
        string warehouse "nullable; the warehouse the norm was learned for"
        date as_of_date
        int window_days
        int sample
        int loaded_sample
        int van_days "days in the window the route's van loaded anything (d5e6f7a8b9c0)"
        numeric van_ready_usual_min "minutes after local midnight by which the van was ready on coverage of the days; NULL below min_days"
        numeric van_ready_p50_min
        numeric van_ready_latest_min
        numeric loading_from_p50_min "when the dock's first scan usually lands"
        int pick_days
        numeric pick_done_usual_min "the same for the last pick, for a route without a loading step"
        numeric pick_done_p50_min
        string departure_time_mode "HHMM"
        numeric coverage
        string rule_version
        datetime computed_at
    }
    analytics_at_risk_settings {
        uuid id PK
        string customer_code "soft tenant key, unique"
        bool enabled
        int warn_before_min "minutes before the van's usual ready time at which an unfinished delivery is flagged (d5e6f7a8b9c0)"
        int gone_after_min "minutes of quiet on the dock after the usual time before the van is taken as gone"
        int min_days "days of van history a route needs before its rhythm counts"
        int held_after_min "minutes past the van's usual time before a delivery held it (e6f7a8b9c0d1)"
        int window_days
        int close_grace_min
        numeric coverage
        string updated_by
        datetime updated_at
    }
    analytics_at_risk_tenant_state {
        uuid id PK
        string customer_code "soft tenant key, unique"
        datetime last_evaluated_at
        date last_profiled_date
        int open_rows
        text last_error
        datetime updated_at
    }

    analytics_at_risk_deliveries ||..o{ analytics_at_risk_checks : "delivery_id (soft)"
    analytics_at_risk_deliveries ||..o{ analytics_at_risk_route_profiles : "learned from closed rows (soft)"
    analytics_settled_rows ||..o{ analytics_at_risk_deliveries : "delivery_route and pick_release read (soft)"
    analytics_lookup_values ||..o{ analytics_at_risk_deliveries : "pick line lookup read (soft)"
    analytics_facts ||..o{ analytics_at_risk_deliveries : "packages and loads read (soft)"
    log_transactions ||..o{ analytics_at_risk_deliveries : "departures of past days read by the backfill (soft)"
```

Unique keys: `analytics_at_risk_deliveries (customer_code, company, delivery_number, departure_date)` (NULLS NOT DISTINCT; the company since chunk 290, because a delivery number is a WMS company's own), `analytics_at_risk_route_profiles (customer_code, company, warehouse, route, as_of_date)`, `analytics_at_risk_settings (customer_code)`, `analytics_at_risk_tenant_state (customer_code)`.
Read indexes on the deliveries table: `(customer_code, departure_date, tier)` for the board and history, `(customer_code, departure_at) WHERE status = 'open'` for the close sweep, `(customer_code, checked_at DESC) WHERE checked_at IS NOT NULL` for the checked view, `(customer_code, route, departure_date)` for the profile aggregate.

### One writer per table

For every analytics table the rule is absolute: **exactly one component may write it.**
Two writers to one aggregate is how totals silently diverge, and it is not recoverable without a full rebuild.
The existing log tables do not follow that rule and pretending otherwise would be misleading - the one-writer rule is what the analytics work commits to, not a property inherited from the pipeline.

| Table | Sole writer |
| --- | --- |
| `analytics_pending_windows` | the ticket publisher, inside the transaction that changed the data |
| `analytics_facts`, `analytics_fact_ledger`, `analytics_tenant_state`, `analytics_quality_issues` | the analytics worker |
| `analytics_hourly_rollups`, `analytics_daily_rollups`, `analytics_monthly_rollups` | the rollup folder |
| `analytics_metrics` | the API that the interface writes definitions through |
| `analytics_at_risk_route_profiles`, `analytics_at_risk_tenant_state` | the at-risk worker |
| `analytics_at_risk_checks`, `analytics_at_risk_settings` | the at-risk API (the worker appends a `reopened` ledger row through the same store function) |
| `analytics_at_risk_deliveries` | the ONE exception, by design: the at-risk worker owns every state column and the API owns only the five `check*` columns and nothing else; the two sets are disjoint, so neither can overwrite the other's word |

### Rollups store additive ROLES, never finished answers

The measure columns are named for what they compose as - `sum_value`, `count_value`, `sum_sq`, `min_value`, `max_value`, `histogram` - rather than numbered `measure1..measure8`.

That is the complete set of additive primitives: sums and counts direct, averages as sum+count, variance as sum/sum_sq/count, percentiles as a 20-bucket log histogram, first and last as min/max.
Naming them makes the rule structural instead of conventional: **there is no column an average could be written into**, so "averaging twelve monthly averages is not the yearly average" stops being something a reviewer has to catch.
Averages and percentiles are finished at READ time from the stored components.

Folding is then one uniform operation at every level and for every metric - sums add, counts add, mins take the min, maxes take the max, histograms add element-wise - and nothing consults which measure it is looking at.

The cost, accepted deliberately: a definition needing one sum and two counts cannot share one set of role columns, so a row is keyed per **(definition, measure, dimensions, bucket)**.
The consumption metric therefore emits three rows per bucket rather than one.

### Mixed-grain partitioning

Unlike subsystem 2, these tables are **not** all cut by day.
`app/persistence/partitioning.py` carries a per-table `Grain` (daily, monthly or yearly), and `app/services/workers/log_partition_worker.py` carries a per-table retention policy.

| Table | Partition key | Grain | Retention |
| --- | --- | --- | --- |
| `analytics_facts` | `event_time` | monthly | **never dropped** |
| `analytics_fact_ledger` | `recorded_at` | monthly | **never dropped** |
| `analytics_daily_rollups` | `business_date` | yearly | **never dropped** |
| `analytics_hourly_rollups` | `bucket_start` | daily | 90 days |
| `analytics_quality_issues` | `detected_at` | monthly | 365 days |
| `analytics_monthly_rollups` | - | not partitioned | forever |

The three marked "never dropped" are not merely long-lived.
Their raw source is dropped at 60 days, so a dropped partition there could not be rebuilt from anything at all.
Before the retention policy could be stated per table, registering one of them would have had the worker delete it a month at a time - which is why the partition manager had to be extended before this schema could exist.

**Nullable keys differ from subsystem 2 on purpose.**
`analytics_facts.event_time` is nullable because it inherits that from `log_transactions.started_at`: a transaction whose entries all lack a parsable timestamp has none.
The other four keys are computed by the worker and are `NOT NULL` - a rollup bucket, a ledger write instant and a quarantine timestamp are always known.
Allowing a NULL there would mean a row that no bucket owns, sitting in a `DEFAULT` partition that no reader prunes and no retention pass reclaims.

Every partitioned table still gets a `DEFAULT` partition, but here it is insurance against a key falling outside the provisioned runway rather than against a NULL.

## Subsystem 9: Microsoft Teams bot

The Teams bot is one Microsoft registration serving many customer organisations.
Every message carries the sender's Entra tenant id, set by Microsoft, and `teams_tenant_bindings` turns that id into a `customer_code`, the only key the debugging agent understands.
Postgres is the source of truth; the bot edge on AWS reads a mirrored DynamoDB copy, and `mirrored_at` older than `updated_at` means the consumer must push the row again.
`teams_conversation_turns` keeps the last questions and answers per Teams conversation so a follow-up question carries context.
The binding's `customer_code` is an enforced foreign key: a binding to a missing log space must fail at write time.
`tenant_companies` (chunk 278) records each WMS company a data space's rows carry, discovered by itself as `not_configured`; an Admin enables, disables and names it, and a live space has one enabled company.
`customers.test_of` links a permanent test space to the live space whose Admins may look at it.
No read depends on either yet.
`tenant_sites` (stage D, step 4) names the warehouses a customer runs for the eSmart Eye Teams app: the `warehouse` value as it appears on the rows, a display name and the switcher order.
The consumer computes the Home snapshot once for the whole customer and once per active site and mirrors them to the edge under one key prefix, `EYE#<customer_code>`; a site of a missing log space must fail at write time, so the key is an enforced foreign key too.
The turns carry the soft tenant key like the log tables, so a tenant purge can remove them and a turn can never be replayed into another tenant's question.
Since stage D step 6 the answer row also carries who asked, the site, the typed blocks and the times, so the same table is the Ask history of the Teams app: the consumer mirrors one person's last 30 days to the edge (`EYE#<customer>` / `USER#<object id>#HISTORY` and one `TURN` row per answer) and purges older turns every hour (`teams_history_retention_days`).
Access control (stage D, step 7) is the matrix of screen 07 as data: `access_roles` and `access_capabilities` are seeded from `app/services/access/matrix.yaml`, `access_role_capabilities` holds one state per cell per customer (seeded from the file on first use, changed by an Admin in the app), `teams_users` is a person (Entra object id) within a customer with a role, `teams_user_sites` the sites they may see (none when `all_sites`), `teams_user_capabilities` a per-person override of a cell set by an Admin or granted for good by an approval, `access_approvals` the queue of requests an approver decides (a newcomer's access, more sites or another role; 24 h expiry; since chunk 277 no matrix cell is "with approval"), and `audit_events` every permission decision that changed data, append-only, purged after 90 days.
Since 27 Nov 2026 (migration `b4e9f7a1c3d8`) roles are per customer: `access_customer_roles` holds the roles a customer added and a row for each built-in role it renamed or retired; a built-in role it left alone has no row and is read from the matrix file.
A new role's code is also inserted into the shared `access_roles`, so the foreign keys of `teams_users` and `access_role_capabilities` are unchanged.
Every one of them is a real foreign key to the customer; the effective record a person gets is computed in `app/services/access/records.py` and mirrored to the edge.
Since step 43 a person can be invited by email before they sign in: a `teams_users` row with status `pending` and no `object_id`, claimed at their first sign-in (`claimed_at`), expired after `TEAMS_INVITE_DAYS`.
Emails are stored lower case and are unique per customer, and an invite must be to one of the `email_domains` on the customer's `teams_tenant_bindings`.
Advisories (stage D, step 9) are what the agents found: `advisories` holds one row per thing (unique on `customer_code` + `company` + `dedup_key`, NULLS NOT DISTINCT, since chunk 290), kept open while the agent keeps finding it, resolved with reason `cleared` when it stops, reopened on the same row when it returns, and moved by people to `acknowledged`, `snoozed`, `dismissed` or `resolved` with an `audit_events` line each (`advisory.<action>`; since step 17 one command may act on up to 50 at once, one line each); since step 17 each row says its `kind` and what it is `about` in words (`app/services/advisories/kinds.py`), so the tab groups the feed without parsing titles; `advisory_agents` is each agent's switch and cadence per customer, seeded from `app/services/advisories/registry.py` on the first tick (Delivery, Stock controller and Location on; the others off with a reason); `advisory_agent_runs` the ledger of every run with what it opened, resolved or raised.
Since chunk 324 `issue_next_steps` holds each kind's "What to do next" list, one row per step in order, for one company and one site or the whole company (`site_id` NULL; unique on `customer_code` + `company` + `site_id` + `kind` + `position`, NULLS NOT DISTINCT); each step names an action from `app/services/advisories/next_steps.py`, and a kind with no list of its own shows the default there (`docs/issue-next-steps.md`).

Since chunk 336 `stock_level_settings` holds the numbers that decide a stock level (size limits, noise rules, release limits) for a site or one item at a site (unique on `customer_code` + `site_id` + `item_number` + `setting`, NULLS NOT DISTINCT); a setting not stored is the site's, then the default in `app/services/advisories/levels.py`.
`stock_not_raised` holds the count gaps and short items the rules hid, with the reason, replaced after each complete stock run.
`stock_level_versions` (chunk 336e) counts the changes to each site's stock levels; the LEVELS row carries it as its source_version, and the edge's table refuses an older row.
`delivery_explanations` (chunk 358) holds why a delivery that did not match is explained, for the Teams Deliveries page: one row per delivery of a site of a company (unique on `customer_code` + `company` + `site_id` + `delivery_number`, NULLS NOT DISTINCT), with the reason a person chose, a note, who and when; removing the row takes the explanation back.
Both are read with the application's own session and are not in the scoped reader's registry.
All three are real foreign keys to the customer; the agents read `analytics_at_risk_deliveries` and `analytics_facts`, never a table of their own.
Notification groups (stage D, step 12) route what the agents and the schedules produce: `notification_groups` is a named route per customer (the topics it takes as a JSON list, the lowest severity it takes, enabled), `notification_group_channels` the Teams channels it posts to (`customer_notification_channels`, by webhook), `notification_group_members` the people who see it in the app; `teams_tasks.target_group_id` names the group a schedule posts to.
Since chunk 247 (28 Nov 2026, migration `c5f0a8b2d4e9`, program step 3) a group is about some sites: every site of the customer (`notification_groups.all_sites`) or the ones listed in `notification_group_sites`.
An advisory reaches a group only when its place is one of the group's sites, and a routine sent to a group's channels reads inside those sites and its owner's own.
The group's name is shown and posted with its sites in front ("BRI · Stock alerts"); the stored `name` stays plain.
Since chunk 298 (5 Dec 2026, migration `f0c6e8a2d4b7`) a group is also approved for one WMS company (`notification_groups.company`, the company in use when the group was made or last saved).
A routine's result is posted to a group only when it is that company's and inside the group's sites, and this is checked again at the moment of posting.
A result that was made and then not delivered, because its owner or its destination lost the scope meanwhile, is discarded and its owner is told with a `teams_notifications` row of kind `routine_not_delivered`, which carries the scope label and no figure.
Since chunk 299 (5 Dec 2026, migration `a2c8e0f4b6d9`) an Admin publishes a routine as a template: a row in `teams_task_templates` for one company, for every site (`site_ids` NULL) or for the sites listed.
A template is not a routine: no row of it is claimed by the routine clock, and it names no owner, no destination and no site of its publisher.
Since chunk 306c (6 Dec 2026, migration `d9a3c5e7f1b4`, Phase 4 Triggers) a person may keep check triggers: `teams_triggers` says which issue-based check, how severe (High only or Medium or higher), which days and sites, and whether it tells its owner and/or posts to one channel; `teams_trigger_firings` has one row per trigger and issue, so nothing is told twice, and an owner's triggers on one channel share five cards an hour.
A scheduled report may post to one chosen channel (`teams_tasks.target_channel_id`).
Since step 90 (5 Dec 2026, migration `b4d6f8a0c2e5`) an Admin can look at a company of the linked test space instead of live data: one `teams_test_modes` row per person of the live space while they do, naming the test space and the company, kept until they go back to live.
It has two enforced foreign keys to `customers`: the live space (`customer_code`) and the test space (`test_space`).
`tenant_companies.last_tested_at` is when someone last chose that test company ("Last used"), and `teams_conversation_turns.test_label` ("Test · 940") marks an answer read from test data, so the history says so and the agent's memory never mixes test and live turns.
A person adopts one, which makes an ordinary `teams_tasks` row they own, saved with their own sites kept inside the template's, with `created_via` "template" and the template named in `source.template_id`.
Retiring a template (`retired_at`) takes it out of the list and leaves the routines made from it as they are.
Since chunks 249 and 250 (28 Nov 2026, migrations `d6a1b9c3e5f0` and `e7b2c0d4f6a1`) a group and a channel belong to who made them (`notification_groups.created_by`, `customer_notification_channels.created_by`) and to Admins: whoever holds the capability `manage_groups` makes groups and connects channels and manages their own, the Admin role manages all of them, and a group posts only to channels its maker connected.
Since chunk 306a (6 Dec 2026, migration `c7e1f3a5b9d2`, Phase 4 Triggers) a channel has a scope and posters: `customer_notification_channels.company` and `all_sites` with `notification_channel_sites`, and `notification_channel_posters` (people or roles who may choose it, with the new capability `post_to_teams_channels`).
`customer_notification_channels.gets_web_alerts` says whether the web app's alerts (rules, Notify team, rollups) come to it; it was true for every channel that existed, so their recipients did not change, and a channel connected from Teams starts false.
Since chunk 251 (28 Nov 2026, migration `f8c3d1e5a7b2`, program step 3) a routine set up for a colleague is a row in `teams_task_proposals` until the colleague answers.
Accepting makes a `teams_tasks` row the colleague owns, marked with `proposed_by`, so a run always reads with the access of the person it is for.
A person has at most as many active routines as the customer allows (`preferences` area `routines`, 20 until an Admin sets another), and a routine pauses itself after three failed runs in a row or when its owner no longer has access (`teams_tasks.pause_reason`).
Since chunk 252 (28 Nov 2026, migration `a9d4e2f6b8c3`, program step 3) `teams_notifications` is the ledger of what a person is told under their Teams bell.
A row is written with the routine run it is about, when the routine's owner ticked `teams_tasks.notify_bell`, and the consumer hands queued rows to the edge, which speaks to Microsoft.
Since chunk 255 a row is also written with a watch's event when it is an alert and the watch's owner ticked `watches.notify_bell`.
A person's quiet hours live in `preferences` (area `notify`, the person's own); a row queued inside them carries `hold_until` and is not handed over before then.
Since chunk 262 (29 Nov 2026, migration `d3a7c5e9f1b2`) a row is also the welcome bell: written with the `teams_users` change that invites, creates, activates or restores a person, with `user_id` pointing at that user so People shows what became of it.
The edge installs the app for the person before ringing, and an invited person, who has no object id yet, is reached by `email` instead; one of `object_id` and `email` is always set.
Routing is one lookup at dispatch; a finding no group takes goes nowhere, so a new channel receives nothing until a group takes it.
The cap (stage D, step 13) bounds how many: a group sends at most `notification_groups.max_per_hour` advisory cards per clock hour, and `advisory_announcements` is its ledger, one line per advisory sent or held in an hour (`window_start`) plus the hour's `notice` line (the card that says the group went quiet) and `summary` line (the card that lists what was held once the hour is over).
Held is recorded, not dropped, so which findings a summary covered stays answerable; the summary line is written before the card is sent, so a restart never repeats it.
The watchlist (stage D, step 14) is what a person chose to keep an eye on: `watches` holds one active watch per person and thing (a partial unique index on `customer_code`, `owner_object_id`, `kind`, `entity_id` where the status is active), with the kind (delivery, route, location, zone, product, measure), the reference the kind needs to find it again (`entity_ref`, such as a delivery's row id or a zone's locations), the alert rule, the live value and status the consumer's watches loop refreshes on the kind's cadence, and how and when it ended (stopped, delivered, until, access, swapped, not_found).
`watch_events` is one line per status change (never per number moving), with a sequence unique per watch, whether the change is one the alert rule names, and when the person saw it; `watch_not_now` remembers a "Not now" to Ask's suggestion for a day.
Conditions ("when fill rate drops below") are measure watches since this step; the migration stops any condition schedule that remained in `teams_tasks`.
Tasks (stage D, step 10) are the reminders and schedules of the Tasks tab: `teams_tasks` holds both kinds (`kind` reminder | schedule) with the spec as JSON (`when`: once at a moment, recurring on weekdays at a time, or a condition such as fill rate below a line) and `next_fire_at`, the moment the consumer's loop acts, so a restart loses nothing; `teams_task_runs` is the ledger, one row per planned firing, unique on (`task_id`, `planned_at`), so a firing happens exactly once (outcomes sent, skipped, missed, failed; since step 15 also done, and each row says how it was triggered: by the clock, by hand, or by the person's own tick, with their note); runs older than 30 days are purged.
A task belongs to one person (`owner_object_id`), runs its attached question with that person's access, and is audited in `audit_events` as `task.<action>`.
`teams_conversations` (step 6b) is the header of each thread: the page starts a new conversation id whenever the person asks for one, the agent replays only that thread's turns, and the rail lists threads by title with their turns inside; the header is a soft reference to its turns by `conversation_id` and goes with them in the purge.
`agent_runs` is the run ledger: the consumer inserts one row per edge job id before it runs the model, and the unique `request_id` decides who wins a redelivery.
A row still `running` means another consumer has the question (unless `claimed_at` is older than the queue's visibility window, when the claim is taken over); a row that is `done` carries the posted answer in `result`, replayed as it is.
`agent_traces` is what each run did, for audit and troubleshooting: the gateway stores one row per run from every channel (Teams and both web ask endpoints) after the answer exists.
It holds the question and answer, every tool call with arguments, result, timing and outcome, every guard verdict, the model usage, the profile and code versions, and the error when the run raised; secrets are redacted and results capped before the row is built.
A run retried after a stale claim gets its own `trace_id`; `request_id` ties the attempts together.
`quota_windows` and `agent_in_flight` are the gateway's admission counters, shared by every consumer and web process: one `quota_windows` row per tenant and hour (`user_id` empty) and one per person and hour, and one `agent_in_flight` row per admitted run until it is released.
Every admission for a tenant runs under one Postgres advisory lock, sweeps the tenant's expired in-flight rows (by `deadline_at`) and day-old hourly rows, then decides; a refusal writes nothing.
`usage_daily` is the agent's model usage summed per tenant, UTC day, provider and model: the gateway adds every run's calls after the run, whatever way it ended (calls, failed calls, tokens in, out and read from cache, latency, and the cost priced from the operator's list, NULL once any call ran on an unpriced model), one upsert per row with atomic increments.
`agent_usage_events` is the usage log: one row per agent run, whatever way it ended, with the request id (one per message from a person), the run id, who asked and where, the task and tier, the outcome, and the model calls by provider, model and purpose.
It holds no question text, no answer text and no tool result, which is what lets usage be shown by role and site; rows older than `AGENT_USAGE_RETENTION_DAYS` are deleted by the consumer's retention loop.
`agent_focus_subjects` is the agent's conversation memory (chunk 381): one row per run that read data inside an Ask conversation, saying what the turn was about as fields (the selected site, the arguments of its data tool calls, and whether the person typed them or a model only chose them).
It holds no question text, no answer text and no figure; it records the data space, the company and the sites the run could read (`data_space`, `company`, `covered_sites`, `covers_every_site`), and reading back returns a subject only to a scope of the same space and company that holds every one of those sites today; rows go with the history retention (`TEAMS_HISTORY_RETENTION_DAYS`), a tenant purge and a person's deletion.
`agent_pending_choices` holds the open clarification cards (chunk 386): one row per card shown when a follow-up fits two earlier subjects equally, with the question to continue, what was already decided about it and the view it was asked in.
A button press claims a row exactly once (one UPDATE that matches only an open, unexpired card of the same person, conversation, site, company and data space); the next message of the conversation closes it; expired rows are deleted by the consumer's retention loop, and a tenant purge and a person's deletion remove them.
`workflow_runs` and `workflow_steps` are the orchestrator's state (chunk 408, Gate 2 chunk H): one row per workflow run, such as a weekly review, and one per step of it, with the step's agent, stage, input, typed result, status, attempts and failure code.
The orchestrator writes a step when it starts and again when it ends, so after a crash a resume reuses the steps that are `done` and runs only the others; a step never writes, so running one again repeats a read, never a change.
A run is owned by one process: `claimed_by` is its claim token and `claimed_at` its last renewal (every few minutes while a stage runs); every write names the token, so a process that was taken over cannot overwrite the new owner, and a resume takes over only a run nobody renewed for ten minutes, in one UPDATE.
A step's foreign key is (`customer_code`, `run_id`), so a step can only belong to a run of its own tenant.
`workflow_version` is the plan's version plus a fingerprint of its agents; a run is resumed only under the same one, so a report never mixes old and new rules.
`failure` is an approved code (`timeout`, `error`, `wrong_result`, `interrupted`), never an exception's text; a tenant purge removes both tables' rows, and the consumer's retention sweep deletes runs (with their steps) that finished, or started without finishing, more than `AGENT_WORKFLOW_RETENTION_DAYS` ago (30, the owner's choice of 22 Dec 2026, like conversation history).

```mermaid
erDiagram
    customers {
        string customer_code UK
    }

    teams_tenant_bindings {
        uuid id PK
        string tenant_id UK "Entra tenant GUID"
        string customer_code FK "-> customers.customer_code (CASCADE)"
        bool enabled "false switches the bot off for the tenant"
        string display_name
        string_array email_domains "the customer's email domains; invites only to these (step 43)"
        string created_by
        datetime mirrored_at "when the edge copy last matched; NULL = never"
        datetime created_at
        datetime updated_at
    }

    tenant_sites {
        string customer_code PK,FK "-> customers.customer_code (CASCADE)"
        string site_id PK "the warehouse value on the rows, as stored"
        string name "display name for the site switcher"
        int sort_order
        bool active "false hides the site from the switcher"
        datetime created_at
        datetime updated_at
    }

    tenant_companies {
        string customer_code PK,FK "-> customers.customer_code (CASCADE)"
        string company PK "the WMS company number on the rows, as sent"
        string name "nullable; the Admin's name for it"
        string state "not_configured | enabled | disabled"
        datetime first_seen_at
        datetime last_seen_at
        string reviewed_by "nullable; who last enabled, disabled or named it"
        datetime reviewed_at "nullable"
        datetime last_tested_at "nullable; when someone last chose this test company (step 90)"
        datetime created_at
    }

    teams_test_modes {
        string customer_code PK,FK "the live space -> customers.customer_code (CASCADE)"
        string user_object_id PK "Entra object id of the person in Test"
        string test_space FK "the linked test space -> customers.customer_code (CASCADE)"
        string company "the test company looked at, enabled in test_space"
        datetime started_at
    }

    teams_triggers {
        uuid id PK
        string customer_code FK "customers (CASCADE)"
        string company "the company it was made in; only issues of it fire it"
        string owner_object_id "Entra object id of whoever made it; only they change it"
        string check_id "one of the four issue-based checks"
        string min_severity "high (High only) | medium (Medium or higher)"
        string days "any | weekdays"
        bool all_sites
        jsonb site_ids "while all_sites is false"
        bool notify_me "the owner's bell"
        uuid channel_id FK "customer_notification_channels; SET NULL; null = Post to Teams off"
        bool enabled
        string created_by
        datetime created_at
        datetime updated_at
    }

    teams_trigger_firings {
        uuid id PK
        uuid trigger_id FK "teams_triggers (CASCADE); unique with advisory_id"
        string customer_code "soft tenant key"
        uuid advisory_id "the issue (soft)"
        string owner_object_id "the cap is shared per owner and channel"
        uuid channel_id "the channel when it fired (soft)"
        string bell "sent | skipped | off"
        string post "sent | held | already_posted | skipped | off"
        string reason "why a telling was skipped; never the result"
        datetime fired_at
    }

    tenant_site_places {
        uuid id PK
        string customer_code FK "with site_id -> tenant_sites (CASCADE); unique with site_id, company, warehouse"
        string site_id FK
        string company "nullable; the WMS company number on the rows, null = any company"
        string warehouse "the warehouse value on the rows, as stored"
        string created_by "nullable"
        datetime created_at
    }

    access_roles {
        string code PK "the six built-in roles, plus every code a customer added"
        string name
        int sort_order
    }

    access_customer_roles {
        string customer_code PK,FK
        string code PK,FK "a role this customer added, or a built-in one it renamed or retired"
        string name "this customer's name for the role"
        int sort_order
        boolean is_active "false = retired"
        string copied_from "the role a new role's permissions started from"
        datetime updated_at
        string updated_by
    }

    access_capabilities {
        string code PK "view_own_site, view_all_sites, ask, run_actions, manage_users, approve, configure_agents, manage_groups, export"
        string name
        int sort_order
    }

    access_role_capabilities {
        string customer_code PK,FK "customers; seeded per customer from matrix.yaml"
        string role_code PK,FK "access_roles"
        string capability_code PK,FK "access_capabilities"
        string state "allowed | no (with_approval retired, chunk 277)"
        datetime updated_at
        string updated_by
    }

    teams_users {
        uuid id PK
        string customer_code FK "customers; unique with object_id"
        string object_id "Entra object id; NULL while an email invite is pending"
        string display_name
        string email "lower case; unique per customer (partial index on lower(email))"
        string role_code FK "access_roles"
        bool all_sites
        string status "active | pending | dormant | deactivated | expired"
        date starts_on
        string note
        string created_by
        datetime created_at
        datetime updated_at
        datetime last_active_at "the last question answered"
        string tenant_id "the Entra directory the person last used the app from (chunk 253); the bell needs it"
        datetime deactivated_at
        datetime claimed_at "when an email invite was claimed at the first sign-in"
        datetime app_readded_at "when an Admin last re-added the app (chunk 266)"
    }

    teams_user_sites {
        uuid user_id PK,FK "teams_users, cascade"
        string customer_code FK "tenant_sites, with site_id"
        string site_id PK
    }

    teams_user_capabilities {
        uuid user_id PK,FK "teams_users, cascade"
        string capability_code PK,FK "access_capabilities"
        string state "overrides the matrix cell for this person"
        string granted_by
        datetime granted_at
        uuid approval_id "the approval that granted it, if any"
    }

    access_approvals {
        uuid id PK
        string customer_code FK "customers"
        string reference "USR-2041, ACC-311, ACT-17; unique per customer"
        string kind "create_user | change_role | grant_capability | add_sites | run_action | export | access_request (chunk 265: a person asking for themselves) | role_request (chunk 270)"
        string requested_by "object id"
        string requested_by_name
        string requested_via "ask | admin | advisory"
        string site_id
        string title
        string detail
        jsonb payload
        string status "pending | approved | declined | expired | withdrawn | ended"
        string decided_by
        datetime decided_at
        jsonb changes "what the approver altered"
        string note
        datetime expires_at "24 h after the request"
        datetime created_at
    }

    audit_events {
        uuid id PK
        string customer_code FK "customers; indexed with at"
        datetime at
        string actor_object_id
        string actor_name
        string actor_kind "user | agent | system"
        string action "area.action"
        string capability_code
        string decision "allowed | needs_approval | refused | approved | declined | expired"
        string subject_kind
        string subject_id
        string site_id
        string request_id
        string trace_id
        text text "the sentence the audit list shows"
        jsonb detail
    }

    advisories {
        uuid id PK
        string customer_code FK "customers; unique with company and dedup_key; indexed with status, opened_at"
        string site_id
        string company "nullable; the WMS company of the row the agent read, chunk 231"
        string agent "delivery | stock | location | ..."
        string severity "high | medium | low"
        string title
        text evidence
        text impact
        text recommended
        float confidence "0..1 where the agent has one"
        string status "open | acknowledged | snoozed | resolved | dismissed"
        string assignee_object_id
        string assignee_name
        string acknowledged_by
        datetime snoozed_until
        datetime due_at
        string dedup_key "the agent's key for the thing found"
        jsonb source "what it points at (delivery, item, location)"
        string kind "step 17: count_gap | chronic_short | empty_location | delivery_at_risk | other"
        jsonb about "step 17: {kind, id, label, where, area} in words, for the tab's groups"
        jsonb actions "the buttons it offers"
        datetime opened_at
        datetime updated_at
        datetime last_seen_at
        datetime resolved_at
        string resolved_reason "cleared, or the actor's object id"
        datetime notified_at "when the channel was told (HIGH only)"
    }

    advisory_agents {
        string customer_code PK,FK "customers"
        string agent PK
        boolean enabled
        int cadence_seconds
        datetime last_run_at
        datetime next_run_at
        jsonb last_result "opened, resolved, found, error"
        datetime updated_at
        string updated_by
    }

    advisory_agent_runs {
        uuid id PK
        string customer_code FK "customers; indexed with started_at"
        string agent
        datetime started_at
        datetime finished_at
        int opened
        int resolved
        text error
    }

    issue_next_steps {
        uuid id PK
        string customer_code FK "customers; unique with company, site_id, kind, position"
        string company "WMS company; null in a space with no company"
        string site_id "null is the company's own list"
        string kind "count_gap | chronic_short | empty_location | delivery_at_risk | other"
        int position "order of the step, from 0"
        string title
        string line
        string action "next_steps.ACTIONS key; null is read-only"
        datetime updated_at
        string updated_by
    }

    stock_level_settings {
        uuid id PK
        string customer_code FK "customers; unique with site_id, item_number, setting"
        string site_id "the site the issues carry"
        string item_number "null is the whole site"
        string setting "count.KG.high | count.high | noise.high_share | release.medium | ..."
        numeric value
        datetime updated_at
        string updated_by
    }

    stock_level_versions {
        uuid id PK
        string customer_code FK "customers; unique with company, site_id"
        string company
        string site_id
        int version "moved on by every save or reset"
        datetime updated_at
    }

    delivery_explanations {
        uuid id PK
        string customer_code FK "customers; unique with company, site_id, delivery_number"
        string company "null in a data space with no company"
        string site_id "the site the delivery left from"
        string delivery_number
        string reason "damaged_in_transit | picked_short | customer_refused | driver_error | other"
        string note
        string explained_by
        datetime explained_at
    }

    stock_not_raised {
        uuid id PK
        string customer_code FK "customers; indexed with site_id"
        string site_id
        string kind "count_gap | chronic_short"
        string item_number
        string location "null for an item short on releases"
        jsonb figures
        string reason
        float nearness "share of the rule that hid it, 0 to 1"
        datetime judged_at
    }

    teams_tasks {
        uuid id PK
        string customer_code FK "customers; indexed with owner_object_id, status"
        string owner_object_id
        string owner_name
        string kind "reminder | schedule"
        string title
        text note
        string site_id
        string company "nullable; the WMS company the routine is about, saved when it is made (chunk 296)"
        jsonb site_ids "nullable; the fixed list of sites the routine reads, saved when it is made (chunk 296)"
        jsonb when "once | recurring | condition spec"
        string status "active | paused | done | stopped; indexed with next_fire_at"
        datetime next_fire_at
        datetime last_fired_at
        int fire_count
        text query_text "the question re-run on fire"
        jsonb skip_if "advisory or delivery that makes it pointless"
        string target "me | channel"
        uuid target_group_id FK "notification_groups; SET NULL"
        uuid target_channel_id FK "customer_notification_channels; SET NULL; the one channel a schedule posts to (chunk 306c)"
        string show_as "table | chart | summary"
        datetime until
        string created_via "tab | ask | advisory"
        jsonb source
        jsonb last_result "the latest firing's words"
        string proposed_by "who proposed it, when made by accepting a proposal (chunk 251)"
        string proposed_by_name
        int failed_in_a_row "failed runs since the last good one; pauses itself at the limit"
        string pause_reason "why eSmart Eye paused it; null for a person's own pause"
        boolean notify_bell "its owner is told under the Teams bell when it has run (chunk 252); on for a new routine (chunk 255)"
        datetime created_at
        datetime updated_at
        datetime done_at
    }

    notification_groups {
        uuid id PK
        string customer_code FK "customers; unique with name"
        string name
        jsonb topics "advisory:delivery | advisory:stock | advisory:location | schedule"
        string min_severity "high | medium | low"
        int max_per_hour "advisory cards per clock hour; default 5"
        boolean enabled
        boolean all_sites "every site of the customer; true for a group made before chunk 247"
        string company "WMS company the group is approved for; NULL before chunk 298"
        string created_by
        datetime created_at
        datetime updated_at
    }

    notification_group_sites {
        uuid group_id PK,FK "notification_groups"
        string site_id PK "a tenant_sites.site_id; read only while all_sites is false"
    }

    advisory_announcements {
        uuid id PK
        string customer_code FK "customers"
        uuid group_id FK "notification_groups"
        uuid advisory_id FK "advisories; null for notice and summary"
        string status "sent | held | notice | summary"
        datetime window_start "the clock hour"
        datetime at
    }

    notification_group_channels {
        uuid group_id PK,FK "notification_groups"
        uuid channel_id PK,FK "customer_notification_channels"
    }

    watches {
        uuid id PK
        string customer_code FK "customers"
        string owner_object_id "unique with company, kind and entity_id while active"
        string company "the enabled WMS company when the watch was added (chunk 290); NULL before that"
        string kind "delivery | route | location | zone | product | measure"
        string entity_id
        jsonb entity_ref "row id, locations, site"
        string label
        string site_id
        jsonb alert "tier_from | below | above | status_change | show_only"
        boolean notify_bell "its owner is told under the Teams bell when it alerts; on for a new watch (chunk 255)"
        string status "active | ended"
        datetime until
        jsonb last_value
        string last_status
        datetime last_changed_at
        datetime last_checked_at
        datetime next_check_at
        int change_count "the event sequence"
        string ended_reason "stopped | delivered | until | access | swapped | not_found"
    }

    watch_events {
        uuid id PK
        string customer_code FK "customers"
        uuid watch_id FK "watches; unique with seq"
        string owner_object_id
        int seq
        datetime at
        string old_status
        string new_status
        boolean is_alert
        text summary
        jsonb value
        datetime seen_at
    }

    watch_not_now {
        string customer_code PK,FK "customers"
        string owner_object_id PK
        string kind PK
        string entity_id PK
        datetime until
    }

    notification_group_members {
        uuid group_id PK,FK "notification_groups"
        string object_id PK
        string added_by
        datetime added_at
    }

    teams_notifications {
        uuid id PK
        string customer_code FK "customers"
        string object_id "the person told; NULL only for a welcome to an invited person (chunk 262)"
        string email "the invited person's email, when object_id is NULL"
        uuid user_id FK "teams_users, for a welcome: whose it is (CASCADE)"
        string kind "routine_ran | routine_paused | reminder_due | watch_alert | user_welcome | access_restored | routine_not_delivered; unique with subject_id"
        string subject_id "what it is about: a routine run's id, a watch event's id"
        string title
        string text "the preview line, at most 150 characters"
        string tab "the page of the app it opens"
        string status "queued | sent | refused | failed | not_configured | expired | skipped"
        int attempts
        string error
        datetime created_at
        datetime sent_at
        datetime hold_until "the end of the person's quiet hours when queued inside them (chunk 255)"
    }

    teams_task_proposals {
        uuid id PK
        string customer_code FK "customers"
        string sender_object_id
        string sender_name
        string receiver_object_id
        string receiver_name
        jsonb fields "the routine as proposed: kind, title, when, query_text, note, show_as, until"
        string status "waiting | accepted | declined | withdrawn"
        uuid task_id FK "teams_tasks, the routine made from it; SET NULL"
        datetime created_at
        datetime answered_at
    }

    teams_task_templates {
        uuid id PK
        string customer_code FK "customers; indexed with company and retired_at"
        string company "WMS company it was published for"
        jsonb site_ids "the sites it is for, sorted; NULL = every site of the company"
        jsonb fields "the routine as published: kind, title, when (suggested), query_text, note, show_as"
        string published_by
        string published_by_name
        datetime created_at
        datetime retired_at "taken out of the list; routines made from it stay"
        string retired_by
    }

    teams_task_runs {
        uuid id PK
        uuid task_id FK "teams_tasks; unique with planned_at"
        string customer_code FK "customers; indexed with started_at"
        datetime planned_at
        datetime started_at
        datetime finished_at
        string outcome "sent | done | skipped | missed | failed"
        string company "nullable; the company the run read, decided when it started (chunk 297)"
        jsonb site_ids "nullable; the sites the run read, decided when it started (chunk 297)"
        text text
        jsonb blocks
        text error
        string trigger "time | hand | tick (step 15)"
        string by_object_id "nullable; who ran or ticked it"
        string by_name "nullable"
        text note "nullable; the person's own note on done or skipped"
        string trace_id "nullable; soft link to agent_traces.trace_id of the run that answered it"
    }

    teams_conversations {
        uuid id PK
        string customer_code "soft tenant key; unique with conversation_id"
        string conversation_id "tab:<tenant>:<object id>[:<key>]"
        string sender_object_id "who owns the thread; indexed with last_turn_at"
        string title "the first question, cut to 200"
        string site_id "nullable"
        datetime started_at
        datetime last_turn_at
        int turn_count
    }

    teams_conversation_turns {
        uuid id PK
        string conversation_id "Teams conversation id; indexed with created_at"
        string customer_code "soft tenant key; indexed with sender_object_id, created_at"
        string role "user | assistant"
        smallint position "0 question, 1 answer; orders within one instant"
        text content
        string job_id "edge job that produced it, up to 128 characters (chunk 264)"
        datetime created_at
        string sender_object_id "Entra object id of who asked (step 6, nullable)"
        string site_id "the site the page looked at (nullable)"
        jsonb blocks "the typed answer blocks, on the answer row"
        datetime asked_at "nullable"
        datetime answered_at "nullable"
        datetime data_as_of "the figures' watermark when answered (nullable)"
        bool provisional "nullable"
        string test_label "nullable; Test · 940 on an answer read from test data (step 90)"
    }

    agent_runs {
        uuid id PK
        string request_id UK "the edge job id, up to 128 characters (chunk 264); one run per request"
        string customer_code "soft tenant key; indexed with claimed_at"
        string channel "teams"
        string status "running | done"
        datetime claimed_at "older than the visibility window while running = dead consumer"
        datetime finished_at
        int attempts "1 plus one per takeover of a stale claim"
        jsonb result "the AnswerPayload as posted, replayed on redelivery"
    }

    agent_traces {
        uuid id PK
        string trace_id UK "fresh per run; a retried request gets a new one"
        string request_id "the channel's request id; indexed with customer_code"
        string customer_code "soft tenant key; indexed with started_at"
        string principal_id "Entra object id or service:<name>"
        string principal_kind "user | service"
        string profile "analytics | logspace"
        string profile_version "sha256 of the profile file, 12 hex"
        string code_version "short git hash of the running code"
        string model
        string conversation_id
        string conversation_type "personal | group | channel"
        string status "ok | declined | timeout | error"
        string stop_reason
        string declined "manipulation | off_topic"
        datetime started_at
        datetime finished_at
        int duration_ms
        int iterations "tool calls made"
        int retries "0 or 1: one nudged redraft"
        text question "redacted"
        text answer "redacted"
        jsonb guards "verdicts in run order: name, stage, verdict, detail, ms"
        jsonb tool_calls "namespace, name, args (hashed when sensitive), result (capped), ms, ok, result_chars, result_rows, data"
        jsonb withheld_figures
        jsonb usage "model_calls, input_tokens, output_tokens"
        text error "Type: message when the run raised"
        string role_code "nullable; the asker's role at the time of the run"
        jsonb scope "nullable; all_sites, site_ids, categories the run could read"
        string capability_code "nullable; the check that let the run start"
        string capability_outcome "nullable; allowed | with_approval"
        string trigger "ask | routine | watch | brief"
        jsonb model_calls "one per model call in order: round, provider, model, ms, ok, tokens"
        jsonb steps "the model's own text before each tool call, redacted and capped"
        jsonb events "loop events: settled_loop, retry"
    }

    quota_windows {
        string customer_code PK "soft tenant key"
        string user_id PK "empty = the whole tenant; else the person"
        datetime window_start PK "the hour, UTC"
        int used "runs admitted in the hour"
    }

    agent_in_flight {
        string trace_id PK
        string customer_code "soft tenant key; indexed with deadline_at"
        datetime deadline_at "the run's deadline; swept once passed"
    }

    usage_daily {
        string customer_code PK "soft tenant key"
        date day PK "the UTC date the run started"
        string provider PK "ollama | bedrock | anthropic | openai | test"
        string model PK "the model string"
        int calls
        int failed_calls
        bigint input_tokens
        bigint output_tokens
        bigint cached_tokens "input tokens read from the provider's cache"
        numeric cost_usd "priced from ANALYTICS_AGENT_PRICES; NULL once any call was unpriced"
        bigint latency_ms
    }

    agent_usage_events {
        uuid id PK
        string run_id UK "one per attempt; the run's trace id (soft link to agent_traces.trace_id)"
        string request_id "one per message from a person; repeats when an attempt is repeated"
        string parent_run_id "nullable; the workflow run this run is a step of"
        string customer_code "soft tenant key; indexed with started_at and with request_id"
        string user_id "the person's Entra object id, or service:<name>"
        string role_code "nullable; the person's role at that moment"
        string site_id "nullable; the site selected when asking"
        string task "what the model calls were for, e.g. ask.answer"
        string agent "the profile that ran"
        string tier "nullable; small | fast | standard | strong"
        datetime started_at
        int latency_ms
        string outcome "answered | clarified | declined | fixed_reply | withheld | failed"
        int nudges
        int escalations
        int tool_rounds
        jsonb model_calls "per provider, model and purpose: calls, tokens, cost"
        bigint input_tokens
        bigint output_tokens
        numeric cost_usd "the run's cost; NULL when any call ran on an unpriced model"
    }

    agent_focus_subjects {
        uuid id PK
        string request_id UK "the run that read the data; one subject per run"
        string subject_id "the short id the classifier is offered, e.g. s3fa1c2d4"
        string customer_code "soft tenant key; indexed with conversation_id and asked_at"
        string conversation_id "soft link to teams_conversations.conversation_id"
        string partition "empty for Live; test:<label> keeps Test mode apart"
        string sender_object_id "who asked; indexed with customer_code for a person's deletion"
        string site_id "nullable; the view selected at that turn, all or NULL = All sites; a label, not a list"
        datetime asked_at
        jsonb fields "argument name to value of the run's data tool calls; no text, no figure"
        jsonb sources "per field: user_words | clarification_answer | tool_args"
        string provenance "the strongest source among the fields"
        string data_space "the data space the run read in; the test space for a person in Test"
        string company "nullable; the one enabled company the run read in"
        jsonb covered_sites "the sites the run could read, from its data scope"
        boolean covers_every_site "the run's scope read every site of the customer"
    }

    agent_pending_choices {
        uuid id PK
        string choice_id UK "the id a button of the card sends back"
        string customer_code "soft tenant key; indexed with conversation_id and with sender_object_id"
        string conversation_id "soft link to teams_conversations.conversation_id"
        string partition "empty for Live; test:<label> for Test mode"
        string sender_object_id "the one person who may claim the card"
        string site_id "nullable; the site selected when the card was shown"
        string data_space "the data space the card was asked in"
        string company "nullable; the enabled company the card was asked in"
        text question "the question to continue; why the row lives minutes"
        jsonb subject_ids "the subjects on the card; only these can be claimed"
        jsonb decision "kind of work, tool groups, command tool; no text, no figure"
        datetime created_at
        datetime expires_at "half an hour after it was shown"
        datetime closed_at "nullable; set by the one claim that wins or by the next message"
    }

    workflow_runs {
        uuid id PK
        string run_id UK "the run's id; also unique with customer_code, which steps point at"
        string customer_code "soft tenant key; indexed with started_at"
        string workflow "the plan's name, such as weekly_review"
        string workflow_version "the plan's version and its agents' fingerprint; resume needs the same"
        string parent_run_id "nullable; what started the run, such as a schedule firing"
        string status "running, done, partial or failed"
        jsonb input "the workflow's typed input as data, rebuilt on resume"
        datetime started_at
        datetime claimed_at "the owner's last renewal; resume takes over a stale run"
        string claimed_by "the owning process's claim token; every write must name it"
        datetime finished_at "nullable"
    }

    workflow_steps {
        uuid id PK
        string run_id FK "with customer_code to workflow_runs, CASCADE; unique with step_key"
        string customer_code FK "the tenant; part of the foreign key to its run"
        string step_key "the step's key in the plan"
        int stage "0 for the first stage; later stages are handed its results"
        string agent "the declared agent that ran it"
        string status "running, done or failed"
        jsonb input "the workflow input, or which steps were handed on and which are missing"
        jsonb output "nullable; the typed result as data"
        int attempts "attempts started, interrupted ones included; at most 2 across restarts"
        string failure "nullable; timeout, error, wrong_result or interrupted"
        datetime started_at
        datetime finished_at "nullable"
    }

    customers ||--o{ teams_tenant_bindings : "is answered from"
    customers ||--o{ tenant_sites : "runs the sites"
    customers ||--o{ tenant_companies : "carries the companies"
    customers ||--o{ customers : "test space of"
    customers ||--o{ teams_test_modes : "people looking at test data (live space and test space)"
    customers ||..o{ teams_conversation_turns : "tenant of"
    customers ||..o{ teams_conversations : "tenant of"
    customers ||--o{ access_role_capabilities : "matrix of"
    customers ||--o{ teams_users : "people of"
    customers ||--o{ access_approvals : "queue of"
    customers ||--o{ audit_events : "trail of"
    customers ||--o{ advisories : "findings for"
    customers ||--o{ advisory_agents : "switches of"
    customers ||--o{ advisory_agent_runs : "agent runs of"
    customers ||--o{ issue_next_steps : "what to do next lists of"
    customers ||--o{ stock_level_settings : "stock level settings of"
    customers ||--o{ stock_not_raised : "gaps not raised of"
    customers ||--o{ stock_level_versions : "stock level versions of"
    customers ||--o{ delivery_explanations : "delivery explanations of"
    advisories ||..o{ audit_events : "acted on (subject_kind advisory)"
    customers ||--o{ teams_tasks : "tasks of"
    customers ||--o{ teams_task_runs : "task firings of"
    teams_tasks ||--o{ teams_task_runs : "fired as"
    customers ||--o{ teams_task_proposals : "proposals of"
    customers ||--o{ teams_task_templates : "templates of"
    teams_task_templates ||..o{ teams_tasks : "adopted as (source.template_id)"
    customers ||--o{ teams_notifications : "bell ledger of"
    teams_users |o--o{ teams_notifications : "welcomed by (CASCADE)"
    teams_task_runs ||..o| teams_notifications : "told about (subject_id)"
    teams_tasks ||--o| teams_task_proposals : "made from (SET NULL)"
    teams_tasks ||..o{ audit_events : "changed (subject_kind task)"
    customers ||--o{ notification_groups : "routes of"
    notification_groups ||--o{ notification_group_channels : "posts to"
    customer_notification_channels ||--o{ notification_group_channels : "taken by"
    notification_groups ||--o{ notification_group_members : "seen by"
    notification_groups ||--o{ notification_group_sites : "is about"
    tenant_sites ||..o{ notification_group_sites : "named by (site_id)"
    notification_groups ||--o{ teams_tasks : "target of (SET NULL)"
    customer_notification_channels ||--o{ teams_tasks : "posted to by (SET NULL)"
    customers ||--o{ advisory_announcements : "announcement ledger of"
    notification_groups ||--o{ advisory_announcements : "sent or held by"
    advisories ||--o{ advisory_announcements : "announced as"
    customers ||--o{ watches : "watchlists of"
    customers ||--o{ watch_events : "watch changes of"
    customers ||--o{ watch_not_now : "not-nows of"
    watches ||--o{ watch_events : "changed as"
    access_roles ||--o{ access_role_capabilities : "row of"
    access_roles ||--o{ access_customer_roles : "code of"
    customers ||--o{ access_customer_roles : "own roles of"
    access_capabilities ||--o{ access_role_capabilities : "column of"
    access_roles ||--o{ teams_users : "role of"
    teams_users ||--o{ teams_user_sites : "may see"
    tenant_sites ||--o{ teams_user_sites : "seen by"
    tenant_sites ||--o{ tenant_site_places : "stands for"
    teams_users ||--o{ teams_user_capabilities : "overrides for"
    access_capabilities ||--o{ teams_user_capabilities : "overridden"
    teams_conversations ||..o{ teams_conversation_turns : "thread of (by conversation_id)"
    customers ||..o{ agent_runs : "tenant of"
    customers ||..o{ agent_traces : "tenant of"
    customers ||..o{ quota_windows : "tenant of"
    customers ||..o{ agent_in_flight : "tenant of"
    customers ||..o{ usage_daily : "tenant of"
    customers ||..o{ agent_usage_events : "tenant of"
    customers ||..o{ agent_focus_subjects : "tenant of"
    customers ||..o{ agent_pending_choices : "tenant of"
    customers ||..o{ workflow_runs : "tenant of"
    customers ||..o{ workflow_steps : "tenant of"
    workflow_runs ||--o{ workflow_steps : "steps of a run (CASCADE)"
```

## Subsystem 10: Tenant secrets

A tenant's secret values live here sealed at rest, never inside another table's JSON: a notification channel's webhook URL today, a data connector's credential later.
Each row is sealed with its own random data key (AES-256-GCM); that data key is wrapped with a master key from settings whose id is stored in `key_id`, so the master key can be rotated by re-wrapping the data keys without touching a single ciphertext (`app/services/secrets/envelope.py`).
`owner` names what the secret belongs to (`notification_channel:<id>`) and `kind` what it is (`webhook_url`); the pair is what a new value replaces.
The referencing row keeps only the secret's id (`customer_notification_channels.config.webhook_url_secret_id`), and every read requires the tenant code, so a secret is never revealed to another tenant.
The API returns a `webhook_url_set` flag and never the value.

```mermaid
erDiagram
    customers {
        string customer_code UK
    }

    tenant_secrets {
        uuid id PK
        string customer_code "soft tenant key; indexed with owner"
        string kind "webhook_url"
        string owner "notification_channel:<id>"
        string key_id "which master key wraps the data key"
        bytes wrapped_key "nonce + data key wrapped by the master key"
        bytes ciphertext "nonce + value sealed by the data key"
        datetime created_at
        datetime rotated_at "last re-wrap"
    }

    customers ||..o{ tenant_secrets : "tenant of"
```

## Subsystem 11: Business dictionary (Gate 2 chunk M)

The business dictionary says what the business means by its words, kept apart from where the data comes from and from how it is run (plan C10; `app/services/business_dictionary/`).
`dictionary_metrics` holds versioned metric definitions: what is counted, the grain, the window rule, how missing data is handled, and which fixed-rule builder (`app/services/report_builders/BUILDERS`) and which of its outputs give the figure, with the words people use for it.
A version moves draft, approved, published; a published version never changes, a newer published version retires it, and any version can be blocked with a reason; at most one version of a metric is published (a partial unique index).
Definitions are shared by every customer, so the table has no `customer_code`; customer-specific source mappings come in a later part of chunk M.
`dictionary_terms` holds the words of the published versions, keyed by the normalised word, so two published metrics can never answer to one word even when two publications race; publishing writes them in the same transaction, and retiring or blocking the version removes them.
`dictionary_sources` (chunk 412) records where facts can come from (a fixed-rule builder, an approved database view, a read-only API) and the adapter code that reaches it; credentials stay in the adapter, never here.
The adapter column is unique: one source per adapter, so the source a mapping names is the read that runs, never a second label on the same read; a new source needs its own adapter.
`dictionary_mappings` binds a published metric to a source for one customer (`customer_code`, the soft tenant key), for some or all of its sites over a covered period, with an explicit precedence; versioned like a metric, one published version per customer, metric and source; the resolver picks the covering published mapping with the lowest precedence and refuses a tie.
A mapping records the metric version it was approved for (`metric_version`); publishing a changed definition serves no old mapping until it is mapped again, and the resolver reads the words, the version and its mappings in one snapshot.
One mapping is published per customer, metric, source and metric version, so a mapping for the next metric version can be staged while the current one serves; publishing locks the bound metric version and rechecks it in the same transaction.
A metric relationship records the version it was checked against (`subject_version`) and is served only while that version is published and its entity is published.
`dictionary_entities` and `dictionary_relationships` hold the things the business talks about and their typed relationships ("fill rate counts pick lines", "fill rate is measured per site", "a pick line belongs to an item"); both ends of a relationship must exist and a metric end must be published.
`dictionary_role_grants` holds who may approve, publish and block: the Data Publisher role as a grant with a scope (`*` for shared definitions, or one customer code), never a hard-coded person; a revoked grant keeps its row with `revoked_at`.

```mermaid
erDiagram
    dictionary_metrics {
        uuid id PK
        string metric_key "unique with version; one published version per key"
        int version
        string status "draft, approved, published, retired or blocked"
        string name
        text counts "what is counted"
        string grain
        text window_rule
        text missing_data "how missing or incomplete data is handled"
        string unit
        string builder "the fixed-rule builder that computes it"
        string output "which of the builder's outputs is the figure"
        jsonb aliases "the words people use for it"
        string created_by
        datetime created_at
        string approved_by "nullable"
        datetime approved_at "nullable"
        string published_by "nullable"
        datetime published_at "nullable"
        datetime retired_at "nullable"
        string blocked_by "nullable"
        datetime blocked_at "nullable"
        text blocked_reason "nullable"
    }

    dictionary_terms {
        string term PK "the normalised word; one published metric per word"
        string metric_key "soft link to dictionary_metrics.metric_key; indexed"
        int version "the published version the word belongs to"
    }

    dictionary_metrics ||..o{ dictionary_terms : "words of the published version"

    dictionary_sources {
        string source_key PK
        string kind "builder, database or api"
        string adapter UK "the code that reaches it, e.g. report_builder:fill_rate; one source per adapter"
        text description
        string created_by
        datetime created_at
    }

    dictionary_mappings {
        uuid id PK
        string customer_code "soft tenant key; indexed with metric_key and status"
        string metric_key "soft link to dictionary_metrics.metric_key"
        int metric_version "the metric version it was approved for; a new version needs a new mapping"
        string source_key FK "dictionary_sources.source_key"
        int version "unique with customer, metric and source"
        string status "draft, approved, published, retired or blocked; one published per binding and metric version"
        jsonb sites "nullable; SQL NULL covers every site"
        date covers_from "nullable"
        date covers_to "nullable"
        int precedence "lower wins; a tie is refused"
        text identity_rule "nullable; how one record is recognised in two sources"
        string created_by
        datetime created_at
        string approved_by "nullable"
        datetime approved_at "nullable"
        string published_by "nullable"
        datetime published_at "nullable"
        datetime retired_at "nullable"
        string blocked_by "nullable"
        datetime blocked_at "nullable"
        text blocked_reason "nullable"
    }

    dictionary_sources ||--o{ dictionary_mappings : "serves"
    dictionary_metrics ||..o{ dictionary_mappings : "mapped for a customer"

    dictionary_entities {
        string entity_key PK
        string kind "site, pick_line, item, route, handheld, delivery or location"
        string name
        jsonb aliases
        string status "published or blocked"
        string created_by
        datetime created_at
    }

    dictionary_relationships {
        uuid id PK
        string subject_kind "metric or entity; indexed with subject_key"
        string subject_key
        int subject_version "nullable; the metric version it was checked against"
        string relation "counts, measured_per or belongs_to"
        string object_kind "entity"
        string object_key
        string status "published or blocked"
        string created_by
        datetime created_at
    }

    dictionary_metrics ||..o{ dictionary_relationships : "counts, measured per"
    dictionary_entities ||..o{ dictionary_relationships : "belongs to"

    dictionary_role_grants {
        uuid id PK
        string principal "Entra object id; soft link to teams_users.object_id"
        string role "data_publisher"
        string scope "* or one customer code"
        string granted_by
        datetime granted_at
        datetime revoked_at "nullable; one live grant per principal, role and scope"
    }
```

## Subsystem 12: MCP servers and approved writes (Gate 2 step K)

These tables hold which outside MCP servers a tenant approved, the tools pinned on each, and every write the agent proposed (`app/persistence/models/mcp.py`, `app/services/mcp/rows.py`; the logic is `app/agent/mcp/`, described in `docs/mcp-tools.md`).
`mcp_servers` has one row per tenant and server: the Streamable HTTP address, the account or project writes land in, the tenant secret that holds its token (`secret_id`, a soft reference to `tenant_secrets.id`, revealed only when it is the same tenant's `mcp_token` owned by `mcp_server:<name>`) and whether it is approved or revoked.
A revoked server keeps its row so the approvals that name it keep their history, but none of its tools is offered or run.
`mcp_pinned_tools` holds each tool pinned to the exact name, description and input schema that were reviewed; `version` is the sha256 of those three, and a row whose text no longer has its version is not used.
`effect` (read or write) is decided by the person who pins the tool, never by the server; the write's recovery policy (`idempotency_argument`, `is_deduplicating`, `lookup_tool`) says how an unclear write may be settled, and `site_argument` names the argument that says which site a call is about (none means only a person who sees every site may use the tool).
A set of pins that is not consistent (a lookup that is not a pinned read) is refused before it is saved, and a pin a stored row set makes inconsistent is not used.
Its foreign key is `(customer_code, server)`, so a pin can only belong to a server of its own tenant, and it goes with its server.
`mcp_action_approvals` has one row per proposed write, stored before its Approve card is sent; `payload_hash` binds the destination, the tool version, the recovery policy, the proposing run's scope (`run_scope`, its sites and company) and the exact arguments; `approval_id` is the operation's own id (run, step, server, tool and arguments), so a resumed workflow finds the same row, and a pending row is replaced by a newer proposal of the same operation only while nobody pressed Approve.
`check_failures` counts the sweeps that failed on a due row; after five it is left for a person.
The executor claims a row in one conditional UPDATE that also stores the idempotency key (the intent), renews the unexpired claim right before the call, then records `done`, `failed` or `unknown`; a pending row can end `refused` or `expired` without any call.
An `unknown` row a later sweep can settle has a `next_check_at`; one only a person can settle has none, so it never fills the sweep's batch.
`server` is a soft reference, so an approval outlives a revoked server, and a tenant purge deletes all three tables' rows.

```mermaid
erDiagram
    customers {
        string customer_code UK
    }

    mcp_servers {
        uuid id PK
        string customer_code "soft tenant key; unique with server"
        string server "the name in mcp.<server>"
        string url "Streamable HTTP address"
        string account "the account or project writes land in"
        uuid secret_id "nullable; soft link to tenant_secrets.id, kind mcp_token"
        string status "approved or revoked"
        string approved_by
        datetime approved_at
        datetime revoked_at "nullable"
    }

    mcp_pinned_tools {
        uuid id PK
        string customer_code FK "with server to mcp_servers, CASCADE"
        string server FK "unique with customer_code and tool_name"
        string tool_name
        string description "as reviewed"
        json input_schema "as reviewed"
        string effect "read or write"
        string idempotency_argument "nullable; where the key is sent"
        bool is_deduplicating "the destination keeps one write per key"
        string lookup_tool "nullable; a pinned read that finds a write by key"
        string site_argument "nullable; the argument naming the call's site"
        string company_argument "nullable; the argument naming the call's company"
        string result_site_field "nullable; the record field holding a read's site"
        string result_company_field "nullable; the record field holding a read's company"
        json result_fields "for a scoped read: the only plain record fields passed on"
        bool is_company_neutral "the pinner confirmed it handles no company's data"
        string version "sha256 of name, description and schema"
        string approved_by
        datetime approved_at
    }

    mcp_action_approvals {
        uuid id PK
        string approval_id "unique with customer_code"
        string customer_code "soft tenant key; indexed with status and claimed_at, and with status and next_check_at"
        string server "soft link to mcp_servers.server"
        string destination "sha256 of address and token reference"
        string tool
        string tool_version
        json recovery_policy "key argument, de-duplication, lookup and its version, site argument"
        json run_scope "the sites and company the proposing run was limited to"
        int check_failures "sweeps that failed on it; five leave it for a person"
        string revision "this proposal's own revision; the card carries it"
        json arguments
        string payload_hash
        string approver "the one person who may approve"
        string proposed_by "request or workflow run"
        string step "workflow step; empty for a question"
        string summary "the card's line"
        string status "pending, claimed, done, failed, unknown, refused, expired"
        string idempotency_key "nullable; set by the claim"
        string claimed_by "nullable; the claiming process's token"
        datetime claimed_at "nullable"
        json outcome "nullable; the answer or the refusal's reason"
        datetime created_at
        datetime expires_at
        datetime finished_at "nullable"
        datetime next_check_at "nullable; when the sweep looks again, NULL = a person settles it"
    }

    customers ||..o{ mcp_servers : "tenant of"
    mcp_servers ||--o{ mcp_pinned_tools : "pinned tools (CASCADE)"
    mcp_servers ||..o{ mcp_action_approvals : "writes proposed to"
    tenant_secrets ||..o{ mcp_servers : "token of"

    tenant_secrets {
        uuid id PK
        string customer_code
    }
```

## Preferences

Added on 27 Nov 2026 (migration `a3d8e6f0b2c7`, chunk 239).

```mermaid
erDiagram
    customers ||--o{ preferences : "has"
    preferences {
        uuid id PK
        string customer_code FK
        string subject_kind "customer, role or user"
        string subject_id "customer code, role code or Entra object id"
        string area "app, ask, routines, a page (advisories) or a role's page default (advisories_default)"
        jsonb settings "the fields that were set; for a page: use and views"
        timestamptz updated_at
        string updated_by
    }
```

- One row per customer, subject and area (`uq_preferences_subject_area`).
- A person's value is the area's built-in default, then the customer's row, then the role's, then their own, field by field, each only where the area may be held at that level (`app/services/preferences/store.py`, `areas.holders`).
- Since chunk 246 (27 Nov 2026, no migration: the columns already fit) a subject can be the customer itself, which holds the line search range (`ask`), and a role holds what "Default" shows on a page as one whole page (`<page>_default`).
- The table is customer-wide data in the scoped data registry and carries the agent reader's row rule.

## Row security for the agent's reader user

Added on 27 Nov 2026 (migration `f2c7d5e9a1b6`, chunk 238).
No table or column changed.

- Every table listed in `app/services/scoped_data/registry.py` has row security switched on and one policy, `agent_reader`.
- The policy is for `SELECT` and reads `customer_code = current_setting('app.reader_customer', true)`.
  A child table without a customer column is matched through its owner, and a shared list is open.
- The policy binds every database user that does not own the table.
  The application's own user owns all tables, so it is not limited.
- The user `rag_agent` (created by the database superuser) has `SELECT` on these tables only, and on the parent of a partitioned table only.
- The statements are generated by `app/services/scoped_data/database_lock.py`; `scripts/grant_agent_reader.py` grants the rights again after the registry changes.

## Full relationship reference

### Enforced foreign keys (solid lines)

| Parent | Child column | On delete |
| --- | --- | --- |
| `jobs.id` | `chunks.job_id` | CASCADE |
| `jobs.id` | `chunks_entity.job_id` | CASCADE |
| `jobs.id` | `embedding_queue.job_id` | CASCADE |
| `jobs.id` | `log_entries.job_id` | CASCADE (re-added by `a1f6d70b3e92`; `LIKE` does not copy foreign keys) |
| `jobs.id` | `log_transactions.job_id` | CASCADE (re-added by `a1f6d70b3e92`) |
| `chunks.id` | `chunks.parent_id` (self) | CASCADE |
| `chunks.id` | `embedding_queue.chunk_id` | CASCADE |
| `chunks_entity.id` | `embedding_queue.chunk_entity_id` | CASCADE |

| `log_ssh_sources.id` | `log_ssh_file_checkpoints.source_id` | CASCADE |
| `customers.customer_code` | `customer_display_names.customer_code` | CASCADE |
| `customers.customer_code` | `logspace_presence.customer_code` | CASCADE |
| `customers.customer_code` | `teams_tenant_bindings.customer_code` | CASCADE |
| `customers.customer_code` | `tenant_sites.customer_code` | CASCADE |
| `customers.customer_code` | `tenant_companies.customer_code` | CASCADE |
| `customers.customer_code` | `customers.test_of` | SET NULL |
| `tenant_sites (customer_code, site_id)` | `tenant_site_places (customer_code, site_id)` | CASCADE |
| `customers.customer_code` | `access_role_capabilities.customer_code` | CASCADE |
| `customers.customer_code` | `access_customer_roles.customer_code` | CASCADE |
| `access_roles.code` | `access_customer_roles.code` | NO ACTION |
| `customers.customer_code` | `teams_users.customer_code` | CASCADE |
| `customers.customer_code` | `access_approvals.customer_code` | CASCADE |
| `customers.customer_code` | `audit_events.customer_code` | CASCADE |
| `customers.customer_code` | `advisories.customer_code` | CASCADE |
| `customers.customer_code` | `advisory_agents.customer_code` | CASCADE |
| `customers.customer_code` | `advisory_agent_runs.customer_code` | CASCADE |
| `customers.customer_code` | `issue_next_steps.customer_code` | CASCADE |
| `customers.customer_code` | `stock_level_settings.customer_code` | CASCADE |
| `customers.customer_code` | `stock_not_raised.customer_code` | CASCADE |
| `customers.customer_code` | `stock_level_versions.customer_code` | CASCADE |
| `customers.customer_code` | `delivery_explanations.customer_code` | CASCADE |
| `customers.customer_code` | `teams_tasks.customer_code` | CASCADE |
| `customers.customer_code` | `teams_task_runs.customer_code` | CASCADE |
| `teams_tasks.id` | `teams_task_runs.task_id` | CASCADE |
| `teams_tasks.id` | `teams_task_proposals.task_id` | SET NULL |
| `customers.customer_code` | `teams_task_proposals.customer_code` | CASCADE |
| `customers.customer_code` | `teams_task_templates.customer_code` | CASCADE |
| `customers.customer_code` | `teams_test_modes.customer_code` | CASCADE |
| `customers.customer_code` | `teams_test_modes.test_space` | CASCADE |
| `customers.customer_code` | `teams_notifications.customer_code` | CASCADE |
| `teams_users.id` | `teams_notifications.user_id` | CASCADE |
| `customers.customer_code` | `notification_groups.customer_code` | CASCADE |
| `notification_groups.id` | `notification_group_channels.group_id` | CASCADE |
| `customer_notification_channels.id` | `notification_group_channels.channel_id` | CASCADE |
| `customer_notification_channels.id` | `notification_channel_sites.channel_id` | CASCADE |
| `customer_notification_channels.id` | `notification_channel_posters.channel_id` | CASCADE |
| `notification_groups.id` | `notification_group_members.group_id` | CASCADE |
| `notification_groups.id` | `notification_group_sites.group_id` | CASCADE |
| `notification_groups.id` | `teams_tasks.target_group_id` | SET NULL |
| `customer_notification_channels.id` | `teams_tasks.target_channel_id` | SET NULL |
| `customers.customer_code` | `teams_triggers.customer_code` | CASCADE |
| `customer_notification_channels.id` | `teams_triggers.channel_id` | SET NULL |
| `teams_triggers.id` | `teams_trigger_firings.trigger_id` | CASCADE |
| `customers.customer_code` | `advisory_announcements.customer_code` | CASCADE |
| `notification_groups.id` | `advisory_announcements.group_id` | CASCADE |
| `advisories.id` | `advisory_announcements.advisory_id` | CASCADE |
| `customers.customer_code` | `watches.customer_code` | CASCADE |
| `customers.customer_code` | `watch_events.customer_code` | CASCADE |
| `watches.id` | `watch_events.watch_id` | CASCADE |
| `customers.customer_code` | `watch_not_now.customer_code` | CASCADE |
| `notification_events.id` | `notification_deliveries.event_id` | CASCADE |
| `customer_notification_channels.id` | `notification_deliveries.channel_id` | SET NULL |
| `workflow_runs.(customer_code, run_id)` | `workflow_steps.(customer_code, run_id)` | CASCADE |
| `mcp_servers.(customer_code, server)` | `mcp_pinned_tools.(customer_code, server)` | CASCADE |
| `dictionary_sources.source_key` | `dictionary_mappings.source_key` | NO ACTION (a source with mappings is not deleted) |

The nine `analytics_*` tables add **no rows to this table**. They have no enforced foreign keys of any kind, including to `jobs`, so nothing cascades on their behalf and a tenant purge must delete from each of them explicitly.

### Soft references (dashed lines, no database constraint)

| Logical parent | Referencing column | Meaning |
| --- | --- | --- |
| `customers.customer_code` | `customer_code` on jobs, log_entries, log_transactions, log_regroup_pending, log_regroup_runs, log_ssh_sources, log_ssh_file_checkpoints, log_ssh_fetch_runs, log_source_objects, handheld_events, handheld_sessions, handheld_devices, source_rejected_lines, saved_views, idempotency_keys, teams_conversation_turns, agent_runs, agent_traces, quota_windows, agent_in_flight, usage_daily, agent_usage_events, agent_focus_subjects, agent_pending_choices, workflow_runs, workflow_steps, dictionary_mappings, tenant_secrets, mcp_servers, mcp_pinned_tools, mcp_action_approvals, the notification tables, and every `analytics_*` table including the ML and forecast ones | tenant partition key |
| `teams_users.object_id` | `dictionary_role_grants.principal`, `dictionary_metrics.created_by`, `approved_by`, `published_by`, `blocked_by` | who holds or used the Data Publisher role (no tenant key: definitions are shared) |
| `log_source_objects.id` | `source_object_id` on handheld_events, source_rejected_lines | the queued byte range a row came from; no FK, the row must outlive the queue row |
| `handheld_sessions (customer_code, session_id)` | `handheld_events (customer_code, session_id)` | the session an event belongs to; no FK, the session row is recomputed from the events |
| `handheld_devices (customer_code, device_name)` | `handheld_sessions (customer_code, device_name)` | the handheld a session ran on; no FK, the device row is recomputed from the sessions |
| `log_transactions.reqid` | `handheld_events.req_id` | the WMS's record of the same call; not unique on the WMS side, no FK |
| `tenant_sites.site_id` | `notification_group_sites.site_id` | a site a notification group is about; no FK, as on the access tables' site lists |
| `teams_task_runs.id` | `teams_notifications.subject_id` | the run a bell notification is about; a string, no FK, so other kinds can point elsewhere later |
| `teams_task_templates.id` | `teams_tasks.source` (`template_id`) | the template a routine was adopted from; inside a JSON field, no FK, so retiring or removing a template never touches the routine |
| `analytics_metrics.id` | `definition_id` on the three rollup tables | which definition a rollup row belongs to; no FK because a FK from a partitioned child made the log partitions undroppable once already |
| `analytics_feature_sets.id` | `analytics_predictions.feature_set_id` | which training set the model behind a prediction was built from; nullable |
| `analytics_forecast_runs.id` | `analytics_predictions.run_id`, `analytics_forecast_series.last_run_id` | which forecast pass wrote the row; nullable, no FK |
| `analytics_at_risk_deliveries.id` | `analytics_at_risk_checks.delivery_id` | which delivery row an acknowledgement was about; the row is rewritten every minute, the ledger row never |
| `tenant_secrets.id` | `customer_notification_channels.config.webhook_url_secret_id` (inside the JSON) | the sealed webhook URL of the channel; deleted with the channel, and with the tenant |
| `tenant_secrets.id` | `mcp_servers.secret_id` | the token of an approved MCP server; revealed for the same tenant only |
| `mcp_servers (customer_code, server)` | `mcp_action_approvals (customer_code, server)` | the server a write was proposed to; no FK, an approval outlives a revoked server |
| `analytics_settled_rows` (`delivery_route`, `pick_release`), `analytics_lookup_values` (`pick line`), `analytics_facts` (three package methods) | `analytics_at_risk_deliveries` | the board is assembled from these four reads every minute; a relationship in data flow, not a column reference |
| `analytics_settled_rows` (`pick_release`) | `analytics_predictions.actual` | the actual is read from the settled rows after the bucket closes and written onto the prediction; a relationship in data flow, not a column reference |
| `log_transactions.id` | `analytics_facts.source_transaction_id` | which transaction this fact was derived from; no FK, and deliberately survives the transaction being dropped at 60 days |
| `log_transactions.id` | `analytics_fact_ledger.source_transaction_id` | same, per version |
| `log_transactions.id` | `analytics_quality_issues.source_transaction_id` | nullable: a row can be unusable precisely because its identity could not be read |
| `jobs.id` | `log_regroup_pending.job_id` | nullable, no FK |
| `log_ssh_sources.id` | `log_ssh_fetch_runs.source_id` | nullable, no FK (null = all sources) |
| `log_ssh_sources.id` | `log_source_objects.source_id` | nullable, no FK - deleting a source must not delete ingestion evidence |
| `jobs.id` | `log_source_objects.job_id` | nullable, no FK; transitional, set by the parse worker |
| `notification_rules.id` | `notification_events.rule_id` | provenance, no FK |
| future `log_flow` | `log_transactions.flow_id` | Phase-3 hook, no FK |
| `log_entries.id` | `log_entry_assignment.entry_id` | FK removed in `f04b7c29ae13` so daily partitions can be dropped; cleared explicitly by every delete path |
| `log_transactions.id` | `log_entry_assignment.transaction_id` | same |

| `chunks.id` / `chunks_entity.id` | `embeddings.id` (string) | app-level key into the pgvector table |
